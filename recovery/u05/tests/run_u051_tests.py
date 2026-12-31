#!/usr/bin/env python3
"""U05.1 isolated acceptance tests (mock llama-swap/Seppia, dynamic ports).

Covers the U05.1 gaps on top of the already-passing U05 16-test suite:
  * Responses API compat: Codex native multi-agent agent_message, custom tool
    (apply_patch) request/response rewrite, namespace flattening, full history
    resume, SSE + non-stream, stateful-request rejection
  * CUDA sticky fault detection -> unload -> reload self-heal
  * unload / GPU yield <-> new request admission mutual exclusion
  * upstream-down self-heal
  * usage recorder: graceful close flush, write failure retry/recovery,
    queue backlog metric, /gate/health exposure
  * emergency gateway (stateless recovery path) against a real mock backend
"""
from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
U05 = HERE.parent
RECOVERY = (U05 / "recovery") if (U05 / "recovery").is_dir() else U05
PYTHON = sys.executable
TEST_KEY = "u05-test-swap-key-not-production"

sys.path.insert(0, str(HERE))
sys.path.insert(0, str(RECOVERY))

import run_isolated_tests as base  # noqa: E402
from control_plane.usage_recorder import USAGE_SCHEMA, UsageRecorder  # noqa: E402

free_port = base.free_port
wait_port = base.wait_port
wait_port_closed = base.wait_port_closed
http_json = base.http_json
get_port_pids = base.get_port_pids
kill_pid = base.kill_pid
ResultRecorder = base.ResultRecorder


def sse_collect(port: int, path: str, body: Dict[str, Any], headers: Optional[Dict[str, str]] = None, timeout: float = 30.0) -> Tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "Accept": "text/event-stream", "X-LLM-Client": "u051-test"}
    if headers:
        hdrs.update(headers)
    try:
        conn.request("POST", path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return int(resp.status), raw.decode("utf-8", "replace")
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


def codex_payload(last_text: str, history_turns: int = 0) -> Dict[str, Any]:
    inp: List[Dict[str, Any]] = [
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "You are Codex."}]},
    ]
    for i in range(history_turns):
        inp.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"turn {i} question"}]})
        inp.append({"type": "reasoning", "id": f"rs_{i}", "summary": [], "encrypted_content": f"pirten_ref:v1:{i}"})
        inp.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"turn {i} answer"}]})
        inp.append({"type": "function_call", "call_id": f"call_{i}", "name": "exec_command", "arguments": json.dumps({"cmd": f"echo {i}"})})
        inp.append({"type": "function_call_output", "call_id": f"call_{i}", "output": f"{i}"})
        inp.append({"type": "custom_tool_call", "call_id": f"ctc_{i}", "name": "apply_patch", "input": "*** Begin Patch\n*** End Patch"})
        inp.append({"type": "custom_tool_call_output", "call_id": f"ctc_{i}", "output": "Success."})
    inp.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": last_text}]})
    return {
        "model": "local-coder",
        "instructions": "You are Codex, a coding agent.",
        "stream": True,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "prompt_cache_key": "u051-test",
        "reasoning": {"effort": "high", "summary": "auto"},
        "text": {"verbosity": "medium"},
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [
            {
                "type": "function",
                "name": "exec_command",
                "description": "Run a command",
                "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}, "required": ["cmd"]},
            },
            {
                "type": "custom",
                "name": "apply_patch",
                "description": "Apply a patch",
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
        ],
        "input": inp,
    }


def agent_message_payload() -> Dict[str, Any]:
    """Codex native multi-agent: sub-agent reports back with an agent_message item."""
    p = codex_payload("PATCH_ME")
    p["input"].append(
        {
            "type": "agent_message",
            "id": "amsg_01a2c776-956a-70d1-afec-5d2eefc04b97",
            "author": "/root",
            "recipient": "/root/tmp_sources",
            "content": [
                {"type": "input_text", "text": "Message Type: NEW_TASK\nTask name: /root/tmp_sources\nSender: /root\nPayload:\n"},
                {"type": "encrypted_content", "encrypted_content": "gAAAAABrNRxN" + "x" * 200},
            ],
        }
    )
    p["input"].append({"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": "time"}})
    p["input"].append(
        {
            "type": "tool_search_output",
            "id": "tso_1",
            "call_id": "c9",
            "tools": [{"type": "namespace", "name": "mcp__codex_app", "tools": [{"type": "function", "name": "list_threads"}]}],
        }
    )
    return p


class U051Harness(base.Harness):
    def start_mock(self, unload_delay: float = 0.0):  # type: ignore[override]
        super().start_mock(unload_delay=unload_delay)

    def mock_state(self) -> Dict[str, Any]:
        s, obj = http_json("GET", self.mock_admin + "/__admin/state")
        assert s == 200, (s, obj)
        return obj


def usage_rows(db_path: Path, where: str = "", params: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
    conn = sqlite3.connect(str(db_path))
    try:
        q = "SELECT endpoint, status, stream, input_tokens, output_tokens, rid, model FROM usage_log"
        if where:
            q += " WHERE " + where
        return list(conn.execute(q, params).fetchall())
    finally:
        conn.close()


def main() -> int:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    work_root = U05 / "logs" / f"u051_{stamp}"
    work_root.mkdir(parents=True, exist_ok=True)
    rec = ResultRecorder()
    evidence: Dict[str, Any] = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "work_dir": str(work_root)}
    h = U051Harness(work_root / "main", "main")
    h.start_mock(unload_delay=0.5)
    h.start_coordinator()

    def ensure_active():
        s, obj = http_json(
            "POST",
            h.pub + "/v1/chat/completions",
            {"model": "local-coder", "messages": [{"role": "user", "content": "warm"}], "max_tokens": 4, "stream": False},
            timeout=30,
        )
        assert s == 200, (s, obj)
        return obj

    try:
        # ------------------------------------------------------------ A. Codex native stream
        def t_responses_native_stream():
            ensure_active()
            before = h.mock_state()
            status, text = sse_collect(h.public_port, "/v1/responses", agent_message_payload())
            assert status == 200, (status, text[:400])
            events = parse_sse(text)
            names = [e for e, _ in events]
            for want in (
                "response.created",
                "response.output_item.added",
                "response.custom_tool_call_input.delta",
                "response.custom_tool_call_input.done",
                "response.output_item.done",
                "response.completed",
            ):
                assert want in names, (want, names)
            assert "response.function_call_arguments.delta" not in names, names
            patch = "*** Begin Patch\n*** Add File: x.txt\n+hi\n*** End Patch"
            added = [d for e, d in events if e == "response.output_item.added"][0]
            assert added["item"]["type"] == "custom_tool_call" and added["item"]["name"] == "apply_patch", added
            deltas = "".join(d["delta"] for e, d in events if e == "response.custom_tool_call_input.delta")
            assert deltas == patch, (deltas, patch)
            done = [d for e, d in events if e == "response.custom_tool_call_input.done"][0]
            assert done["input"] == patch, done
            item_done = [d for e, d in events if e == "response.output_item.done"][0]
            assert item_done["item"]["type"] == "custom_tool_call" and item_done["item"]["input"] == patch, item_done
            completed = [d for e, d in events if e == "response.completed"][0]
            assert completed["response"]["output"][0]["type"] == "custom_tool_call"
            assert completed["response"]["output"][0]["input"] == patch
            # what the upstream Seppia-like backend actually received
            after = h.mock_state()
            last = after["last_responses_request"]
            assert last["tool_types"] and all(t == "function" for t in last["tool_types"]), last
            assert set(["exec_command", "apply_patch", "list_threads"]).issubset(set(last["tool_names"])), last
            allowed = {"message", "function_call", "function_call_output", "reasoning"}
            assert set(last["input_types"]).issubset(allowed), last
            assert "agent_message" not in last["input_types"] and "custom_tool_call" not in last["input_types"]
            assert after["responses_requests_total"] == before["responses_requests_total"] + 1
            # gate stats + usage row
            s, gh = http_json("GET", h.pub + "/gate/health")
            assert s == 200 and gh["stats"]["responses_compat_adapted"] >= 1, gh.get("stats")
            deadline = time.monotonic() + 3
            rows: List[Tuple[Any, ...]] = []
            while time.monotonic() < deadline:
                rows = usage_rows(h.db_path, "endpoint = ?", ("/v1/responses",))
                if rows:
                    break
                time.sleep(0.05)
            assert rows, "no usage row for /v1/responses"
            return {
                "sse_events": len(events),
                "event_names": names,
                "deltas": deltas,
                "upstream_tool_names": last["tool_names"],
                "upstream_input_types": last["input_types"],
                "gate_stats": {k: gh["stats"][k] for k in ("responses_compat_adapted", "responses_compat_rejected")},
                "usage_row": list(rows[0]),
            }

        rec.run("responses_codex_native_multiagent_stream", t_responses_native_stream)

        # ------------------------------------------------------------ B. history resume + non-stream
        def t_responses_history_nonstream():
            ensure_active()
            p = codex_payload("CALL_TOOL now please", history_turns=12)
            p["stream"] = False
            status, obj = http_json("POST", h.pub + "/v1/responses", p, timeout=30)
            assert status == 200, (status, obj)
            assert isinstance(obj, dict) and obj.get("output"), obj
            first = obj["output"][0]
            assert first["type"] == "function_call" and first["name"] == "exec_command", first
            last = h.mock_state()["last_responses_request"]
            # history fully preserved: 1 dev + 12 turns * 7 items + 1 user = 86 items
            assert last["input_len"] == 86, last["input_len"]
            allowed = {"message", "function_call", "function_call_output", "reasoning"}
            assert set(last["input_types"]).issubset(allowed), last
            assert last["input_types"].count("function_call") == 12 + 12, last["input_types"].count("function_call")
            return {"input_len": last["input_len"], "output_item_type": first["type"], "tool": first["name"]}

        rec.run("responses_history_resume_and_nonstream", t_responses_history_nonstream)

        # ------------------------------------------------------------ B2. history no truncation (U05.2)
        def t_responses_history_no_truncation():
            ensure_active()
            big_shell = "S" * 30000
            big_agent = "A" * 100000
            big_unknown = "U" * 25000
            big_search = "Q" * 20000
            p = codex_payload("PATCH_ME", history_turns=2)
            p["stream"] = False
            p["input"].append({"type": "local_shell_call", "call_id": "ls_1", "action": {"type": "exec", "command": ["cmd", "/c", "echo hi"]}})
            p["input"].append({"type": "local_shell_call_output", "call_id": "ls_1", "output": big_shell})
            p["input"].append({"type": "future_item_v9", "call_id": "fut_1", "payload": big_unknown})
            p["input"].append({"type": "web_search_call", "id": "ws_big", "status": "completed", "action": {"type": "search", "query": big_search}})
            p["input"].append(
                {
                    "type": "agent_message",
                    "author": "/root",
                    "recipient": "/root/sub",
                    "content": [{"type": "input_text", "text": big_agent}],
                }
            )
            status, obj = http_json("POST", h.pub + "/v1/responses", p, timeout=30)
            assert status == 200, (status, obj)
            assert isinstance(obj, dict) and obj.get("output"), obj
            last = h.mock_state()["last_responses_request"]
            expected_min = len(big_shell) + len(big_agent) + len(big_unknown) + len(big_search)
            assert last.get("has_truncation_marker") is False, last
            assert last["input_chars"] >= expected_min, (last["input_chars"], expected_min)
            return {
                "input_len": last["input_len"],
                "input_chars": last["input_chars"],
                "expected_min": expected_min,
                "truncation_marker": last.get("has_truncation_marker"),
            }

        rec.run("responses_history_no_truncation", t_responses_history_no_truncation)

        # ------------------------------------------------------------ C. stateful rejection
        def t_responses_reject_stateful():
            before = h.mock_state()["responses_requests_total"]
            s1, o1 = http_json("POST", h.pub + "/v1/responses", {"model": "local-coder", "previous_response_id": "resp_1", "input": "x"})
            s2, o2 = http_json("POST", h.pub + "/v1/responses", {"model": "local-coder", "background": True, "input": "x"})
            assert s1 == 400 and o1["error"]["code"] == "responses_compat_rejected", (s1, o1)
            assert s2 == 400 and o2["error"]["code"] == "responses_compat_rejected", (s2, o2)
            after = h.mock_state()["responses_requests_total"]
            assert after == before, (before, after)
            s, gh = http_json("GET", h.pub + "/gate/health")
            assert gh["stats"]["responses_compat_rejected"] >= 2, gh["stats"]
            return {"status_previous_response_id": s1, "status_background": s2, "rejected_stat": gh["stats"]["responses_compat_rejected"]}

        rec.run("responses_stateful_rejected_before_upstream", t_responses_reject_stateful)

        # ------------------------------------------------------------ D. CUDA sticky fault recovery
        def t_cuda_fault_recovery():
            ensure_active()
            s, gh0 = http_json("GET", h.pub + "/gate/health")
            assert gh0["state"] == "LLM_ACTIVE", gh0["state"]
            before = h.mock_state()
            s, _ = http_json("POST", h.mock_admin + "/__admin/cuda_fault", {"count": 1})
            assert s == 200
            st, body = http_json(
                "POST",
                h.pub + "/v1/chat/completions",
                {"model": "local-coder", "messages": [{"role": "user", "content": "trigger cuda fault"}], "max_tokens": 4, "stream": False},
                timeout=30,
            )
            assert st == 500, (st, body)
            assert "cuda" in json.dumps(body).lower(), body
            deadline = time.monotonic() + 60
            health: Dict[str, Any] = {}
            while time.monotonic() < deadline:
                s, health = http_json("GET", h.api + "/health")
                if s == 200 and health.get("cuda", {}).get("recoveries", 0) >= 1 and health.get("state") == "LLM_ACTIVE":
                    break
                time.sleep(0.2)
            assert health.get("cuda", {}).get("recoveries", 0) >= 1, health.get("cuda")
            assert health["state"] == "LLM_ACTIVE", health["state"]
            assert health["cuda"]["last_recovery"]["recovered"] is True
            assert health["loaded_tier"]["loaded"] is True
            s, gh = http_json("GET", h.pub + "/gate/health")
            assert gh["stats"]["cuda_faults"] >= 1 and gh["stats"]["cuda_recoveries"] >= 1, gh["stats"]
            after = h.mock_state()
            assert after["unload_calls"] > before["unload_calls"], (before["unload_calls"], after["unload_calls"])
            # the next request is served normally after recovery
            ok = ensure_active()
            # second path: fault surfaced on /v1/responses
            http_json("POST", h.mock_admin + "/__admin/cuda_fault", {"count": 1})
            st2, body2 = http_json("POST", h.pub + "/v1/responses", {"model": "local-coder", "input": "hi", "max_output_tokens": 4, "stream": False}, timeout=30)
            assert st2 == 500, (st2, body2)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                s, health = http_json("GET", h.api + "/health")
                if health.get("cuda", {}).get("recoveries", 0) >= 2 and health.get("state") == "LLM_ACTIVE":
                    break
                time.sleep(0.2)
            assert health["cuda"]["recoveries"] >= 2, health["cuda"]
            s, gh2 = http_json("GET", h.pub + "/gate/health")
            return {
                "cuda_fault_status": st,
                "cuda_fault_body": body if isinstance(body, str) else json.dumps(body)[:200],
                "coordinator_cuda": health["cuda"],
                "gate_stats": {"cuda_faults": gh2["stats"]["cuda_faults"], "cuda_recoveries": gh2["stats"]["cuda_recoveries"]},
                "mock_unload_calls": [before["unload_calls"], after["unload_calls"]],
                "post_recovery_chat": "200",
            }

        rec.run("cuda_sticky_fault_unload_reload_selfheal", t_cuda_fault_recovery)

        # ------------------------------------------------------------ E. yield/unload admission mutex
        def t_unload_admission_mutex():
            ensure_active()
            before = h.mock_state()
            res: Dict[str, Any] = {}

            def do_yield():
                res["yield"] = http_json("POST", h.api + "/v1/gpu/yield", {"purpose": "video", "reason": "u051_mutex"}, timeout=60)

            th = threading.Thread(target=do_yield)
            th.start()
            # admission must already be closed while the yield drains/unloads
            closed_seen = False
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                s, gh = http_json("GET", h.pub + "/gate/health")
                if s == 200 and gh.get("reservation", {}).get("reservation") is None and gh.get("lifecycle", {}).get("admission", {}).get("open") is False:
                    closed_seen = True
                    break
                time.sleep(0.03)
            assert closed_seen, "admission did not close while yield in progress"
            st_mid, body_mid = http_json(
                "POST",
                h.pub + "/v1/chat/completions",
                {"model": "local-coder", "messages": [{"role": "user", "content": "should be refused"}], "max_tokens": 4, "stream": False},
                timeout=10,
            )
            mid_state = h.mock_state()
            assert st_mid == 503, (st_mid, body_mid)
            assert body_mid["error"]["code"] in ("GPU_LLM_UNLOADING", "GPU_RESERVED"), body_mid
            assert mid_state["chat_requests"] == before["chat_requests"], "refused request reached upstream"
            th.join(timeout=60)
            ys, yobj = res["yield"]
            assert ys == 200 and yobj.get("ok"), (ys, yobj)
            token, rid = yobj["reservation_token"], yobj["reservation_rid"]
            st_res, body_res = http_json(
                "POST",
                h.pub + "/v1/chat/completions",
                {"model": "local-coder", "messages": [{"role": "user", "content": "reserved"}], "max_tokens": 4, "stream": False},
                timeout=10,
            )
            assert st_res == 503 and body_res["error"]["code"] == "GPU_RESERVED", (st_res, body_res)
            cs, cobj = http_json("POST", h.api + "/v1/gpu/claim", {"token": token, "rid": rid, "owner": "video"})
            assert cs == 200 and cobj.get("ok"), (cs, cobj)
            # after claim: admission reopens and the next request cold-loads the tier again
            ok = ensure_active()
            # manual forced unload: new requests refused while unloading (mock unload delay 0.5s)
            before2 = h.mock_state()
            res2: Dict[str, Any] = {}

            def do_unload():
                res2["unload"] = http_json("POST", h.api + "/v1/llm/idle/unload", {"reason": "u051_mutex", "force": True}, timeout=60)

            th2 = threading.Thread(target=do_unload)
            th2.start()
            time.sleep(0.15)
            st_mid2, body_mid2 = http_json(
                "POST",
                h.pub + "/v1/chat/completions",
                {"model": "local-coder", "messages": [{"role": "user", "content": "during unload"}], "max_tokens": 4, "stream": False},
                timeout=10,
            )
            mid2 = h.mock_state()
            th2.join(timeout=60)
            us, uobj = res2["unload"]
            assert us == 200 and uobj.get("ok"), (us, uobj)
            assert st_mid2 == 503, (st_mid2, body_mid2)
            assert body_mid2["error"]["code"] == "GPU_LLM_UNLOADING", body_mid2
            assert mid2["chat_requests"] == before2["chat_requests"], "request during unload reached upstream"
            ok2 = ensure_active()  # auto_load brings it back
            return {
                "yield_during_refusal": {"status": st_mid, "code": body_mid["error"]["code"]},
                "reserved_refusal": {"status": st_res, "code": body_res["error"]["code"]},
                "unload_during_refusal": {"status": st_mid2, "code": body_mid2["error"]["code"]},
                "upstream_chat_requests_unchanged": True,
                "recovered_after_claim_and_after_unload": True,
            }

        rec.run("unload_yield_admission_mutual_exclusion", t_unload_admission_mutex)

        # ------------------------------------------------------------ F. upstream-down self-heal
        def t_upstream_down_selfheal():
            ensure_active()
            s, _ = http_json("POST", h.mock_admin + "/unload", {"model": "qwen4-test-256k"}, headers={"Authorization": "Bearer " + TEST_KEY})
            assert s == 200
            assert wait_port_closed(h.tier1_port, 5.0), "tier port did not close"
            before = h.mock_state()
            obj = ensure_active()
            after = h.mock_state()
            s, health = http_json("GET", h.api + "/health")
            assert health["state"] == "LLM_ACTIVE" and health["loaded_tier"]["loaded"] is True, health["state"]
            assert after["chat_requests"] >= before["chat_requests"] + 1
            return {"reloaded": True, "state": health["state"]}

        rec.run("upstream_down_selfheal", t_upstream_down_selfheal)

        # ------------------------------------------------------------ I. /gate/health recorder
        def t_gate_health_recorder():
            s, gh = http_json("GET", h.pub + "/gate/health")
            assert s == 200 and "recorder" in gh, gh.keys()
            r = gh["recorder"]
            for k in ("queue_size", "max_queue_seen", "written", "dropped", "write_errors", "pending", "closed"):
                assert k in r, (k, r)
            assert r["written"] >= 1 and r["closed"] is False
            return r

        rec.run("gate_health_exposes_usage_recorder", t_gate_health_recorder)

        # ------------------------------------------------------------ J. emergency gateway
        def t_emergency_gateway():
            gw_port = free_port()
            tier_wrong_port = free_port()
            tier_port = free_port()
            api_p = free_port()
            pub_p = free_port()
            int_p = free_port()
            wd = work_root / "emergency"
            wd.mkdir(parents=True, exist_ok=True)
            cfg_path = wd / "emergency_config.json"
            cfg = {
                "service": {"host": "127.0.0.1", "port": api_p, "log_dir": str(wd)},
                "llm": {
                    "gateway_port": gw_port,
                    "public_gate_port": pub_p,
                    "gate_port": int_p,
                    "swap_api_key": TEST_KEY,
                    "model": "local-coder",
                    "active_tier": "abliterated_vision256k",
                    "tiers": {
                        # First tier is deliberately the WRONG alias target.
                        "wrong_alias_target": {
                            "model": "qwen4-test-alt",
                            "upstream_port": tier_wrong_port,
                        },
                        "abliterated_vision256k": {
                            "model": "qwen4-test-256k",
                            "upstream_port": tier_port,
                        },
                    },
                },
            }
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            mock_log = open(wd / "mock.log", "w", encoding="utf-8")
            mock_proc = subprocess.Popen(
                [
                    PYTHON,
                    "-B",
                    str(HERE / "mock_llama_swap.py"),
                    "--gateway-port",
                    str(gw_port),
                    "--tiers",
                    f"qwen4-test-alt={tier_wrong_port},qwen4-test-256k={tier_port}",
                    "--api-key",
                    TEST_KEY,
                    "--load-delay",
                    "0.05",
                    "--response-delay",
                    "0.05",
                    "--stream-delay",
                    "0.03",
                ],
                stdout=mock_log,
                stderr=subprocess.STDOUT,
            )
            gw_proc = None
            try:
                assert wait_port(gw_port, 8), "mock did not start"
                gw_out = open(wd / "emergency.out.log", "w", encoding="utf-8")
                gw_proc = subprocess.Popen(
                    [
                        PYTHON,
                        "-B",
                        str(RECOVERY / "emergency" / "emergency_gateway.py"),
                        "--config",
                        str(cfg_path),
                    ],
                    stdout=gw_out,
                    stderr=subprocess.STDOUT,
                )
                assert wait_port(api_p, 8) and wait_port(pub_p, 8) and wait_port(int_p, 8), "emergency gateway did not start"
                s, hh = http_json("GET", f"http://127.0.0.1:{api_p}/health")
                assert s == 200 and hh["mode"] == "emergency_gateway", (s, hh)
                s, txt = http_json("GET", f"http://127.0.0.1:{pub_p}/health")
                assert s == 200 and str(txt).strip() == "OK", (s, txt)
                s, models = http_json("GET", f"http://127.0.0.1:{pub_p}/v1/models")
                assert s == 200 and any(m.get("id") == "qwen4-test-256k" for m in models.get("data", [])), (s, models)
                s, chat = http_json(
                    "POST",
                    f"http://127.0.0.1:{pub_p}/v1/chat/completions",
                    {"model": "local-coder", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 4, "stream": False},
                )
                assert s == 200 and chat["choices"][0]["message"]["content"] == "pong", (s, chat)
                s, ms = http_json("GET", f"http://127.0.0.1:{gw_port}/__admin/state")
                assert s == 200 and ms["chat_models"][-1] == "qwen4-test-256k", (s, ms)
                assert ms["loaded_model"] == "qwen4-test-256k", ms["loaded_model"]
                s, sse_text = sse_collect(
                    pub_p,
                    "/v1/chat/completions",
                    {"model": "local-coder", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                )
                assert s == 200 and "data: [DONE]" in sse_text and "po" in sse_text and "ng" in sse_text, (s, sse_text[:300])
                s, resp = http_json(
                    "POST",
                    f"http://127.0.0.1:{pub_p}/v1/responses",
                    {"model": "local-coder", "input": "hi", "max_output_tokens": 4, "stream": False},
                )
                assert s == 200 and resp.get("object") == "response", (s, resp)
                # Codex-native Responses SSE through the emergency path:
                # custom apply_patch + namespace + agent_message must be adapted
                # and rewritten back to custom_tool_call events.
                codex = agent_message_payload()
                s, codex_raw = sse_collect(pub_p, "/v1/responses", codex, timeout=30)
                codex_events = parse_sse(codex_raw)
                codex_names = [e for e, _ in codex_events]
                assert s == 200, (s, codex_raw[:500])
                assert "response.completed" in codex_names, codex_names
                assert any(
                    n in ("response.custom_tool_call_input.delta", "response.custom_tool_call_input.done")
                    for n in codex_names
                ), codex_names
                s, ms2 = http_json("GET", f"http://127.0.0.1:{gw_port}/__admin/state")
                last_resp = ms2.get("last_responses_request") or {}
                assert last_resp.get("tool_names") == ["exec_command", "apply_patch", "list_threads"], last_resp
                assert "agent_message" not in (last_resp.get("input_types") or []), last_resp
                s, ctrl = http_json("POST", f"http://127.0.0.1:{api_p}/v1/llm/idle/unload", {"force": True})
                assert s == 503 and ctrl["error"] == "emergency_gateway_control_disabled", (s, ctrl)
                # upstream dies -> emergency gateway reports 502 + upstream_ok false, still healthy itself
                mock_proc.terminate()
                mock_proc.wait(timeout=5)
                s, err = http_json("POST", f"http://127.0.0.1:{pub_p}/v1/chat/completions", {"model": "x", "messages": [], "stream": False}, timeout=10)
                assert s == 502, (s, err)
                s, hh2 = http_json("GET", f"http://127.0.0.1:{api_p}/health")
                assert s == 200 and hh2["upstream_ok"] is False, hh2
                return {
                    "api_health": "200 emergency_gateway",
                    "public_health": "200 OK",
                    "models_via_emergency": "200",
                    "chat_nonstream": "pong",
                    "chat_stream": "SSE ok",
                    "responses_nonstream": "200 response",
                    "local_coder_rewritten_to": ms["chat_models"][-1],
                    "codex_responses_stream": {
                        "events": len(codex_events),
                        "custom_tool_events": [
                            n for n in codex_names if "custom_tool_call" in n
                        ][:4],
                        "upstream_tool_names": last_resp.get("tool_names"),
                    },
                    "control_endpoint": "503 emergency_gateway_control_disabled",
                    "upstream_down": "502 + upstream_ok=false",
                }
            finally:
                for p in (gw_proc, mock_proc):
                    if p is not None and p.poll() is None:
                        p.terminate()
                        try:
                            p.wait(timeout=5)
                        except Exception:
                            p.kill()
                try:
                    for port, pids in get_port_pids([api_p, pub_p, int_p, tier_port, tier_wrong_port, gw_port]).items():
                        for pid in pids:
                            kill_pid(pid)
                except Exception:
                    pass

        rec.run("emergency_gateway_isolated", t_emergency_gateway)

        # ------------------------------------------------------------ K. emergency_recover.ps1
        def t_emergency_recover_script():
            """End-to-end isolated test of the independent emergency path.

            Mock llama-swap is already healthy, the tier is initially closed,
            and emergency_recover.ps1 must:
              * leave healthy llama-swap untouched,
              * load the tier on demand through llama-swap,
              * start emergency_gateway.py on isolated ports,
              * be idempotent on a second run (no duplicate gateway).
            """
            gw_port = free_port()
            tier_port = free_port()
            api_p = free_port()
            pub_p = free_port()
            int_p = free_port()
            wd = work_root / "emergency_recover"
            prod_root = wd / "ProdRoot"
            log_dir = prod_root / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            cfg = {
                "service": {
                    "host": "127.0.0.1",
                    "port": api_p,
                    "log_dir": str(log_dir),
                },
                "llm": {
                    "mode": "llama_swap",
                    "manage_swap": False,
                    "swap_api_key": TEST_KEY,
                    "gateway_port": gw_port,
                    "gate_port": int_p,
                    "public_gate_port": pub_p,
                    "model": "local-coder",
                    "active_tier": "abliterated_vision256k",
                    "tiers": {
                        "abliterated_vision256k": {
                            "model": "qwen4-test-256k",
                            "upstream_port": tier_port,
                        }
                    },
                },
            }
            cfg_path = wd / "orchestrator_emergency.json"
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            mock_log = open(wd / "mock.log", "w", encoding="utf-8")
            mock_proc = subprocess.Popen(
                [
                    PYTHON,
                    "-B",
                    str(HERE / "mock_llama_swap.py"),
                    "--gateway-port",
                    str(gw_port),
                    "--tiers",
                    f"qwen4-test-256k={tier_port}",
                    "--api-key",
                    TEST_KEY,
                    "--load-delay",
                    "0.05",
                    "--response-delay",
                    "0.05",
                    "--stream-delay",
                    "0.03",
                ],
                stdout=mock_log,
                stderr=subprocess.STDOUT,
            )
            try:
                assert wait_port(gw_port, 8), "mock did not start"

                def run_recover() -> Tuple[int, Dict[str, Any], str]:
                    cmd = [
                        "powershell.exe",
                        "-NoProfile",
                        "-NonInteractive",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(RECOVERY / "scripts" / "emergency_recover.ps1"),
                        "-ProdRoot",
                        str(prod_root),
                        "-RecoveryDir",
                        str(RECOVERY),
                        "-Config",
                        str(cfg_path),
                        "-Python",
                        PYTHON,
                        "-WaitSeconds",
                        "10",
                    ]
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
                    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
                    obj = json.loads(lines[-1]) if lines else {}
                    return int(r.returncode), obj, r.stdout + r.stderr

                rc1, obj1, out1 = run_recover()
                assert rc1 == 0 and obj1.get("ok") is True, (rc1, out1[-2000:])
                assert wait_port(api_p, 5) and wait_port(pub_p, 5) and wait_port(int_p, 5)
                actions1 = {s["step"]: s["action"] for s in obj1.get("steps", [])}
                assert actions1.get("llama_swap") == "noop", actions1
                assert actions1.get("tier") in ("load_via_llama_swap", "noop"), actions1
                assert actions1.get("gateway") == "started_emergency", actions1

                s, hh = http_json("GET", f"http://127.0.0.1:{api_p}/health")
                assert s == 200 and hh.get("mode") == "emergency_gateway", (s, hh)
                s, chat = http_json(
                    "POST",
                    f"http://127.0.0.1:{pub_p}/v1/chat/completions",
                    {"model": "local-coder", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 4, "stream": False},
                )
                assert s == 200 and chat["choices"][0]["message"]["content"] == "pong", (s, chat)

                pids_before = get_port_pids([api_p, pub_p, int_p])
                rc2, obj2, out2 = run_recover()
                assert rc2 == 0 and obj2.get("ok") is True, (rc2, out2[-2000:])
                actions2 = {s["step"]: s["action"] for s in obj2.get("steps", [])}
                assert actions2.get("llama_swap") == "noop", actions2
                assert actions2.get("tier") == "noop", actions2
                assert actions2.get("gateway") == "noop", actions2
                pids_after = get_port_pids([api_p, pub_p, int_p])
                assert pids_before == pids_after, (pids_before, pids_after)
                return {
                    "first_run": actions1,
                    "second_run_idempotent": actions2,
                    "gateway_pids_unchanged": pids_before,
                }
            finally:
                # Safety net: kill only dynamically allocated test ports.
                try:
                    for port, pids in get_port_pids([api_p, pub_p, int_p, tier_port, gw_port]).items():
                        for pid in pids:
                            kill_pid(pid)
                except Exception:
                    pass
                if mock_proc.poll() is None:
                    mock_proc.terminate()
                    try:
                        mock_proc.wait(timeout=5)
                    except Exception:
                        mock_proc.kill()
                mock_log.close()

        rec.run("emergency_recover_script_isolated", t_emergency_recover_script)

    except Exception:
        rec.run("main_suite_fatal", lambda: (_ for _ in ()).throw(RuntimeError(traceback.format_exc())))
    finally:
        h.cleanup()

    # ------------------------------------------------------------ in-process usage recorder tests
    def t_usage_close_flush():
        tmp = Path(tempfile.mkdtemp(prefix="u051_usage_"))
        db = tmp / "usage.db"
        r = UsageRecorder(str(db), True)
        for i in range(40):
            r.record(
                ts=time.time(), ts_end=time.time(), alias="local-coder", model="m", client="t", endpoint="/v1/chat/completions",
                stream=False, status=200, usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                ttft_ms=1, latency_ms=2, error="", rid=f"r{i}",
            )
        report = r.close(timeout=5.0)
        conn = sqlite3.connect(str(db))
        n = conn.execute("SELECT COUNT(*) FROM usage_log").fetchone()[0]
        conn.close()
        assert n == 40, n
        assert report["ok"] is True and report["written"] == 40 and report["pending"] == 0, report
        assert r.snapshot()["closed"] is True
        return {"rows_after_close": n, "close_report": report}

    def t_usage_write_failure_backlog():
        tmp = Path(tempfile.mkdtemp(prefix="u051_usage_fail_"))
        db = tmp / "usage.db"
        r = UsageRecorder(str(db), True, queue_max=1000, max_retries=1, retry_backoff_s=0.05, busy_timeout_ms=100)
        # hold a write lock so the writer's executemany fails with "database is locked"
        blocker = sqlite3.connect(str(db), timeout=1.0)
        blocker.execute("BEGIN IMMEDIATE")
        for i in range(150):
            r.record(
                ts=time.time(), ts_end=time.time(), alias="local-coder", model="m", client="t", endpoint="/v1/chat/completions",
                stream=False, status=200, usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                ttft_ms=1, latency_ms=2, error="", rid=f"f{i}",
            )
        time.sleep(1.2)
        snap_fail = r.snapshot()
        assert snap_fail["write_errors"] >= 1, snap_fail
        assert "locked" in (snap_fail["last_error"] or "").lower(), snap_fail
        assert snap_fail["written"] == 0, snap_fail
        assert snap_fail["pending"] > 0, snap_fail
        assert snap_fail["max_queue_seen"] >= 1, snap_fail
        assert snap_fail["pending"] + snap_fail["dropped"] == 150, snap_fail
        blocker.rollback()
        blocker.close()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            snap = r.snapshot()
            if snap["written"] >= 150 and snap["pending"] == 0:
                break
            time.sleep(0.1)
        snap_ok = r.snapshot()
        assert snap_ok["written"] == 150 and snap_ok["pending"] == 0, snap_ok
        # fatal connection error path: drop the table -> reconnect + schema re-create + retry
        c2 = sqlite3.connect(str(db))
        c2.execute("DROP TABLE usage_log")
        c2.commit()
        c2.close()
        for i in range(3):
            r.record(
                ts=time.time(), ts_end=time.time(), alias="local-coder", model="m", client="t", endpoint="/v1/chat/completions",
                stream=False, status=200, usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                ttft_ms=1, latency_ms=2, error="", rid=f"d{i}",
            )
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            snap2 = r.snapshot()
            if snap2["reconnects"] >= 1 and snap2["written"] >= 153:
                break
            time.sleep(0.1)
        snap2 = r.snapshot()
        report = r.close(timeout=5.0)
        conn = sqlite3.connect(str(db))
        n = conn.execute("SELECT COUNT(*) FROM usage_log").fetchone()[0]
        conn.close()
        assert snap2["reconnects"] >= 1, snap2
        assert snap2["written"] == 153, snap2
        # DROP TABLE discarded the earlier 150 rows; the reconnected recorder
        # re-created the schema and persisted the 3 post-drop rows.
        assert n == 3, n
        return {
            "while_locked": snap_fail,
            "after_unlock": snap_ok,
            "after_drop_table": snap2,
            "close_report": report,
            "rows_in_db": n,
        }

    rec.run("usage_recorder_close_flush", t_usage_close_flush)
    rec.run("usage_recorder_write_failure_retry_backlog", t_usage_write_failure_backlog)

    evidence["results"] = rec.results
    evidence["passed"] = sum(1 for r in rec.results if r["ok"])
    evidence["failed"] = sum(1 for r in rec.results if not r["ok"])
    evidence["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    ev_path = U05 / "evidence" / "u051_isolated_tests.json"
    ev_path.parent.mkdir(parents=True, exist_ok=True)
    ev_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"RESULT passed={evidence['passed']} failed={evidence['failed']} evidence={ev_path}")
    return 0 if evidence["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

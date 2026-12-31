#!/usr/bin/env python3
"""Unit tests for the reconstructed Responses API compat layer (no network)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

_U05 = Path(__file__).resolve().parent.parent
RECOVERY = (_U05 / "recovery") if (_U05 / "recovery").is_dir() else _U05
sys.path.insert(0, str(RECOVERY))

from control_plane.responses_compat import (  # noqa: E402
    ResponsesStreamAdapter,
    adapt_responses_request,
    extract_input_text,
    transform_response_json,
)


def codex_request() -> dict:
    return {
        "model": "local-coder",
        "instructions": "You are Codex.",
        "stream": True,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "prompt_cache_key": "abc",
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
        "input": [
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "dev"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix bug"}]},
            {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "pirten_ref:v1:xx"},
            {"type": "function_call", "call_id": "call_1", "name": "exec_command", "arguments": "{\"cmd\":\"ls\"}"},
            {"type": "function_call_output", "call_id": "call_1", "output": "a.txt"},
            {"type": "custom_tool_call", "call_id": "call_2", "name": "apply_patch", "input": "*** Begin Patch\n*** End Patch"},
            {"type": "custom_tool_call_output", "call_id": "call_2", "output": "Done!"},
            {
                "type": "agent_message",
                "id": "amsg_1",
                "author": "/root",
                "recipient": "/root/tmp_sources",
                "content": [
                    {"type": "input_text", "text": "Message Type: NEW_TASK\nTask name: demo"},
                    {"type": "encrypted_content", "encrypted_content": "gAAAA"},
                ],
            },
            {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": "time"}},
            {"type": "tool_search_call", "id": "tsc_1", "call_id": "c9", "arguments": {"query": "mcp time"}},
            {
                "type": "tool_search_output",
                "id": "tso_1",
                "call_id": "c9",
                "tools": [{"type": "namespace", "name": "mcp__codex_app", "tools": [{"type": "function", "name": "list_threads"}]}],
            },
        ],
    }


def test_request_adaptation():
    up, plan = adapt_responses_request(codex_request())
    assert plan.adapted and not plan.rejected
    assert plan.custom_tool_names == {"apply_patch"}
    names = [(t["type"], t["name"]) for t in up["tools"]]
    assert names == [("function", "exec_command"), ("function", "apply_patch"), ("function", "list_threads")], names
    ap = up["tools"][1]
    assert ap["parameters"]["required"] == ["input"]
    assert "input" in ap["parameters"]["properties"]
    assert "grammar" in ap["description"]
    # every input item must be a Seppia-accepted type
    allowed = {"message", "function_call", "function_call_output", "reasoning"}
    for it in up["input"]:
        assert it["type"] in allowed, it
    by_type = {}
    for it in up["input"]:
        by_type.setdefault(it["type"], []).append(it)
    # custom_tool_call -> function_call with {"input": ...} arguments
    fcs = [x for x in by_type["function_call"] if x["name"] == "apply_patch"]
    assert len(fcs) == 1 and json.loads(fcs[0]["arguments"])["input"] == "*** Begin Patch\n*** End Patch"
    assert any(x["call_id"] == "call_2" and x["output"] == "Done!" for x in by_type["function_call_output"])
    # agent_message -> user message with text, encrypted part dropped
    agent_msgs = [m for m in by_type["message"] if "agent_message from /root to /root/tmp_sources" in m["content"][0]["text"]]
    assert len(agent_msgs) == 1
    assert "Message Type: NEW_TASK" in agent_msgs[0]["content"][0]["text"]
    assert "gAAAA" not in json.dumps(agent_msgs[0])
    # reasoning encrypted_content stripped
    reasoning = by_type["reasoning"][0]
    assert "encrypted_content" not in reasoning
    # web_search / tool_search items became notes, not unknown types
    notes = " ".join(m["content"][0]["text"] for m in by_type["message"])
    assert "[web_search_call]" in notes and "[tool_search_output]" in notes
    # reasons recorded
    assert "input_agent_message->message" in plan.reasons
    assert "tool_custom->function:apply_patch" in plan.reasons
    assert any(r.startswith("tool_namespace_flattened") for r in plan.reasons)
    return {"tools_out": names, "reasons": plan.reasons}


def test_rejections():
    up, plan = adapt_responses_request({"model": "local-coder", "previous_response_id": "resp_1", "input": "x"})
    assert up is None and "previous_response_id" in plan.rejected
    up, plan = adapt_responses_request({"model": "local-coder", "background": True, "input": "x"})
    assert up is None and "background" in plan.rejected
    return {"previous_response_id": "rejected", "background": "rejected"}


def test_plain_request_untouched():
    body = {"model": "local-coder", "input": "hello", "max_output_tokens": 8}
    up, plan = adapt_responses_request(body)
    assert not plan.adapted and up == body
    return {"adapted": False}


def test_stream_rewrite():
    up, plan = adapt_responses_request(codex_request())
    patch = "*** Begin Patch\n*** Add File: a.txt\n+hi\n*** End Patch"
    args = json.dumps({"input": patch})
    events = [
        ("response.created", {"type": "response.created", "response": {"id": "r"}, "sequence_number": 0}),
        (
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {"id": "fc_1", "type": "function_call", "status": "in_progress", "call_id": "call_x", "name": "apply_patch", "arguments": ""},
                "sequence_number": 1,
            },
        ),
        (
            "response.function_call_arguments.delta",
            {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1, "delta": args[:20], "sequence_number": 2},
        ),
        (
            "response.function_call_arguments.delta",
            {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1, "delta": args[20:40], "sequence_number": 3},
        ),
        (
            "response.function_call_arguments.delta",
            {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1, "delta": args[40:], "sequence_number": 4},
        ),
        (
            "response.function_call_arguments.done",
            {"type": "response.function_call_arguments.done", "item_id": "fc_1", "output_index": 1, "arguments": args, "sequence_number": 5},
        ),
        (
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {"id": "fc_1", "type": "function_call", "status": "completed", "call_id": "call_x", "name": "apply_patch", "arguments": args},
                "sequence_number": 6,
            },
        ),
        (
            "response.completed",
            {
                "type": "response.completed",
                "response": {
                    "id": "r",
                    "status": "completed",
                    "output": [
                        {"id": "fc_1", "type": "function_call", "status": "completed", "call_id": "call_x", "name": "apply_patch", "arguments": args}
                    ],
                },
                "sequence_number": 7,
            },
        ),
    ]
    raw = "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events).encode("utf-8")
    adapter = ResponsesStreamAdapter(plan)
    out = b""
    # feed in awkward byte slices (mid-event, mid-UTF8 is avoided by slicing on ASCII boundaries)
    for i in range(0, len(raw), 37):
        out += adapter.feed(raw[i : i + 37])
    out += adapter.finish()
    blocks = [b for b in out.decode("utf-8").strip().split("\n\n") if b.strip()]
    parsed = []
    for b in blocks:
        lines = b.split("\n")
        ev = lines[0][len("event: ") :]
        data = json.loads(lines[1][len("data: ") :])
        parsed.append((ev, data))
    names = [e for e, _ in parsed]
    assert "response.function_call_arguments.delta" not in names
    assert "response.custom_tool_call_input.delta" in names
    assert "response.custom_tool_call_input.done" in names
    added = [d for e, d in parsed if e == "response.output_item.added"][0]
    assert added["item"]["type"] == "custom_tool_call" and added["item"]["input"] == ""
    deltas = "".join(d["delta"] for e, d in parsed if e == "response.custom_tool_call_input.delta")
    assert deltas == patch, (deltas, patch)
    done = [d for e, d in parsed if e == "response.custom_tool_call_input.done"][0]
    assert done["input"] == patch
    item_done = [d for e, d in parsed if e == "response.output_item.done"][0]
    assert item_done["item"]["type"] == "custom_tool_call" and item_done["item"]["input"] == patch
    completed = [d for e, d in parsed if e == "response.completed"][0]
    assert completed["response"]["output"][0]["type"] == "custom_tool_call"
    assert completed["response"]["output"][0]["input"] == patch
    # function tool items pass through untouched
    raw2 = (
        'event: response.output_item.added\ndata: {"type":"response.output_item.added","output_index":1,"item":{"id":"fc_2","type":"function_call","status":"in_progress","call_id":"c2","name":"exec_command","arguments":""},"sequence_number":1}\n\n'
        'event: response.function_call_arguments.delta\ndata: {"type":"response.function_call_arguments.delta","item_id":"fc_2","output_index":1,"delta":"{}","sequence_number":2}\n\n'
    ).encode()
    out2 = adapter.feed(raw2) + adapter.finish()
    assert b"response.function_call_arguments.delta" in out2 and b"exec_command" in out2
    return {"events_in": adapter.events_in, "deltas_reassembled": deltas}


def test_nonstream_rewrite():
    _, plan = adapt_responses_request(codex_request())
    resp = {
        "id": "resp_1",
        "status": "completed",
        "output": [
            {"id": "rs_0", "type": "reasoning", "summary": []},
            {"id": "fc_1", "type": "function_call", "status": "completed", "call_id": "c1", "name": "apply_patch", "arguments": json.dumps({"input": "*** Begin Patch\n*** End Patch"})},
            {"id": "fc_2", "type": "function_call", "status": "completed", "call_id": "c2", "name": "exec_command", "arguments": "{}"},
        ],
    }
    out = transform_response_json(resp, plan)
    assert out["output"][1]["type"] == "custom_tool_call" and out["output"][1]["input"] == "*** Begin Patch\n*** End Patch"
    assert out["output"][2]["type"] == "function_call"
    return {"rewritten": 1}


def test_extract_input_text():
    assert extract_input_text('{"input":"abc"}') == "abc"
    assert extract_input_text('{"input":"a\\"b\\n"}') == 'a"b\n'
    assert extract_input_text("plain text") == "plain text"
    assert extract_input_text({"input": "x"}) == "x"
    return {"ok": True}


def test_no_truncation():
    """U05.2: history items converted to notes must keep the FULL text.

    The U05.1 ``_clip`` helper cut notes at 4000 chars and shell/unknown items
    at 2000 chars, silently dropping valid context from resumed sessions.
    """
    shell_action = {"type": "exec", "command": ["cmd", "/c", "echo " + ("A" * 20000)]}
    shell_output = "B" * 30000
    search_query = "C" * 20000
    compaction_text = "D" * 50000
    unknown_payload = "E" * 25000
    agent_text = "F" * 100000
    fn_output = "G" * 200000
    custom_output = "H" * 150000
    body = {
        "model": "local-coder",
        "stream": False,
        "input": [
            {"type": "local_shell_call", "call_id": "ls_1", "action": shell_action},
            {"type": "local_shell_call_output", "call_id": "ls_1", "output": shell_output},
            {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": search_query}},
            {"type": "compaction", "content": [{"type": "input_text", "text": compaction_text}]},
            {"type": "future_item_v9", "call_id": "fut_1", "payload": unknown_payload},
            {"type": "agent_message", "author": "/root", "recipient": "/root/sub", "content": [{"type": "input_text", "text": agent_text}]},
            {"type": "function_call_output", "call_id": "c1", "output": fn_output},
            {"type": "custom_tool_call_output", "call_id": "c2", "output": custom_output},
        ],
    }
    up, plan = adapt_responses_request(body)
    assert up is not None and not plan.rejected
    dumped = json.dumps(up, ensure_ascii=False)
    assert "[truncated" not in dumped
    for label, payload in (
        ("local_shell_call", "A" * 20000),
        ("local_shell_call_output", shell_output),
        ("web_search_call", search_query),
        ("compaction", compaction_text),
        ("unknown_item", unknown_payload),
        ("agent_message", agent_text),
        ("function_call_output", fn_output),
        ("custom_tool_call_output", custom_output),
    ):
        assert payload in dumped, f"{label} truncated: {len(payload)} chars lost"
    return {"items": len(up["input"]), "max_payload_chars": len(fn_output), "all_preserved": True}


TESTS = [
    ("request_adaptation", test_request_adaptation),
    ("rejections", test_rejections),
    ("plain_request_untouched", test_plain_request_untouched),
    ("stream_rewrite", test_stream_rewrite),
    ("nonstream_rewrite", test_nonstream_rewrite),
    ("extract_input_text", test_extract_input_text),
    ("no_truncation", test_no_truncation),
]


def main() -> int:
    results = []
    ok = True
    for name, fn in TESTS:
        try:
            detail = fn()
            results.append({"name": name, "ok": True, "detail": detail})
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            ok = False
            results.append({"name": name, "ok": False, "error": f"{type(e).__name__}: {e}"})
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    out = Path(__file__).resolve().parent.parent / "evidence" / "responses_compat_unit_tests.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"ok": ok, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

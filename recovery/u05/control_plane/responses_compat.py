"""Responses API compatibility layer: Codex (OpenAI Responses API) -> Seppia v0.7.0.

STATUS: RECONSTRUCTED in U05.1.  The original V13.3 ``responses_compat.py`` was
lost together with the old Coordinator sources; this module re-implements the
compatibility surface from primary evidence:

  * Codex Desktop 0.180 session rollouts (item types and SSE event names the
    client parses: ``response.custom_tool_call_input.delta/done``,
    ``response.function_call_arguments.delta/done``, ``response.output_item.*``)
  * live Seppia v0.7.0 ``/v1/responses`` probes (evidence/probe_seppia_responses.json):
      - rejects tool type ``custom``            -> 400 unsupported tool type: custom
      - rejects input item ``custom_tool_call`` -> 400 unsupported input item type
      - rejects input item ``agent_message``    -> 400 unsupported input item type
      - silently drops ``namespace`` tools      -> model never sees the sub-tools
      - accepts ``function`` tools, ``function_call`` / ``function_call_output``,
        ``reasoning`` (summary), ``message`` (developer/user/assistant)

What is adapted (request):
  * tools ``custom``           -> ``function`` with a single ``input`` string param
  * tools ``namespace``        -> flattened ``function`` tools (bare sub-tool names)
  * tools web_search/local_shell/tool_search -> dropped (not callable upstream)
  * input ``custom_tool_call`` -> ``function_call`` with arguments {"input": ...}
  * input ``custom_tool_call_output`` -> ``function_call_output``
  * input ``agent_message``    -> ``message`` (role user) carrying the text parts
  * input ``reasoning``        -> summary kept, encrypted_content stripped
  * input web_search_call / tool_search_call / tool_search_output /
    local_shell_call(_output) / compaction / unknown -> assistant text notes

U05.2: notes carry the FULL original text.  The U05.1 ``_clip`` helper
truncated history items (notes at 4000 chars, shell/unknown items at 2000)
which silently dropped valid conversation context; it has been removed and
``test_responses_no_truncation`` asserts byte-length preservation.

What is adapted (response, streaming SSE and non-streaming JSON):
  * a ``function_call`` item for a tool Codex declared as ``custom`` is
    rewritten into a ``custom_tool_call`` item; the streamed JSON arguments
    {"input": "..."} are unwrapped into ``response.custom_tool_call_input.delta``
    / ``.done`` events (Codex parses those, not function_call events, for
    custom tools).
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any, Dict, List, Optional, Tuple


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class ResponsesCompatPlan:
    """Per-request adaptation plan shared between request and response sides."""

    def __init__(self) -> None:
        self.is_responses = False
        self.adapted = False
        self.reasons: List[str] = []
        self.custom_tool_names: set = set()
        self.namespace_tools: List[Dict[str, str]] = []
        self.rejected: str = ""

    def note(self, reason: str) -> None:
        self.adapted = True
        if reason not in self.reasons:
            self.reasons.append(reason)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "adapted": self.adapted,
            "reasons": list(self.reasons),
            "custom_tools": sorted(self.custom_tool_names),
            "namespace_tools": list(self.namespace_tools),
            "rejected": self.rejected,
        }


# --------------------------------------------------------------------------- text helpers
def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts: List[str] = []
    if isinstance(content, list):
        for p in content:
            if isinstance(p, str):
                parts.append(p)
                continue
            if not isinstance(p, dict):
                continue
            t = p.get("type")
            if t in ("input_text", "output_text", "text", "summary_text"):
                txt = p.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
            elif t == "input_image":
                parts.append("[image]")
            elif t == "encrypted_content":
                continue
    elif isinstance(content, dict):
        txt = content.get("text")
        if isinstance(txt, str):
            parts.append(txt)
    return "\n".join(parts)


def _note_message(text: str, role: str = "assistant") -> Dict[str, Any]:
    return {
        "type": "message",
        "role": role,
        "content": [{"type": "input_text", "text": text}],
    }


# --------------------------------------------------------------------------- tools
def _custom_tool_to_function(tool: Dict[str, Any], ns_prefix: str = "") -> Dict[str, Any]:
    name = str(tool.get("name") or "")
    desc = str(tool.get("description") or "")
    if ns_prefix:
        desc = f"[{ns_prefix}] {desc}"
    fmt = tool.get("format")
    extra = ""
    if isinstance(fmt, dict):
        syn = str(fmt.get("syntax") or fmt.get("type") or "freeform")
        defn = fmt.get("definition")
        if isinstance(defn, str) and defn:
            extra = (
                f"\n\nFreeform input format ({syn}). Put the complete raw text in the "
                f"`input` string parameter; it must match this grammar:\n{defn}"
            )
        else:
            extra = (
                f"\n\nFreeform input ({syn}). Put the complete raw text in the "
                f"`input` string parameter."
            )
    return {
        "type": "function",
        "name": name,
        "description": (desc + extra).strip(),
        "parameters": {
            "type": "object",
            "properties": {
                "input": {
                    "type": "string",
                    "description": "Complete raw tool input (freeform text).",
                }
            },
            "required": ["input"],
            "additionalProperties": False,
        },
    }


_UNSUPPORTED_TOOL_TYPES = {
    "web_search",
    "web_search_preview",
    "web_search_preview_2025_03_11",
    "local_shell",
    "tool_search",
    "computer_use_preview",
    "image_generation",
    "code_interpreter",
    "file_search",
    "mcp",
}


def _adapt_tools(tools: Any, plan: ResponsesCompatPlan) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not isinstance(tools, list):
        return out
    seen: set = set()
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        ttype = str(tool.get("type") or "")
        if ttype == "function":
            name = str(tool.get("name") or "")
            if not name or name in seen:
                continue
            seen.add(name)
            out.append(tool)
        elif ttype == "custom":
            name = str(tool.get("name") or "")
            if not name or name in seen:
                continue
            seen.add(name)
            plan.custom_tool_names.add(name)
            out.append(_custom_tool_to_function(tool))
            plan.note(f"tool_custom->function:{name}")
        elif ttype == "namespace":
            ns_name = str(tool.get("name") or "namespace")
            sub = tool.get("tools") or []
            plan.note(f"tool_namespace_flattened:{ns_name}")
            if isinstance(sub, list):
                for st in sub:
                    if not isinstance(st, dict):
                        continue
                    stype = str(st.get("type") or "function")
                    sname = str(st.get("name") or "")
                    if not sname or sname in seen:
                        continue
                    seen.add(sname)
                    plan.namespace_tools.append({"namespace": ns_name, "name": sname})
                    if stype == "custom":
                        plan.custom_tool_names.add(sname)
                        out.append(_custom_tool_to_function(st, ns_prefix=ns_name))
                    else:
                        f = dict(st)
                        f["type"] = "function"
                        f["description"] = f"[{ns_name}] {f.get('description') or ''}".strip()
                        out.append(f)
        elif ttype in _UNSUPPORTED_TOOL_TYPES or ttype == "":
            plan.note(f"tool_dropped:{ttype or 'unknown'}")
        else:
            plan.note(f"tool_dropped_unknown:{ttype}")
    return out


# --------------------------------------------------------------------------- input items
def _adapt_input_item(item: Any, plan: ResponsesCompatPlan) -> Any:
    if isinstance(item, str):
        return item
    if not isinstance(item, dict):
        return item
    itype = item.get("type")
    if not itype and "role" in item:
        # {"role": "user", "content": "..."} shorthand
        content = item.get("content")
        if isinstance(content, str):
            content = [{"type": "input_text", "text": content}]
        return {"type": "message", "role": item.get("role"), "content": content or []}

    if itype == "message":
        out = dict(item)
        content = out.get("content")
        if isinstance(content, str):
            out["content"] = [{"type": "input_text", "text": content}]
        return out

    if itype == "function_call":
        out = dict(item)
        args = out.get("arguments")
        if not isinstance(args, str):
            out["arguments"] = _dumps(args if args is not None else {})
            plan.note("function_call_arguments_reencoded")
        if "call_id" not in out and out.get("id"):
            out["call_id"] = out["id"]
        return out

    if itype == "function_call_output":
        out = dict(item)
        output = out.get("output")
        if not isinstance(output, (str, dict)):
            out["output"] = _content_to_text(output) if isinstance(output, list) else _dumps(output)
            plan.note("function_call_output_coerced")
        return out

    if itype == "custom_tool_call":
        plan.note("input_custom_tool_call->function_call")
        raw_input = item.get("input")
        if not isinstance(raw_input, str):
            raw_input = _content_to_text(raw_input)
        return {
            "type": "function_call",
            "call_id": item.get("call_id") or item.get("id") or "",
            "name": item.get("name") or "",
            "arguments": _dumps({"input": raw_input}),
        }

    if itype == "custom_tool_call_output":
        plan.note("input_custom_tool_call_output->function_call_output")
        output = item.get("output")
        if not isinstance(output, str):
            output = _content_to_text(output) if isinstance(output, list) else _dumps(output)
        return {
            "type": "function_call_output",
            "call_id": item.get("call_id") or item.get("id") or "",
            "output": output,
        }

    if itype == "agent_message":
        plan.note("input_agent_message->message")
        text = _content_to_text(item.get("content"))
        author = str(item.get("author") or "agent")
        recipient = str(item.get("recipient") or "agent")
        return {
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": f"[agent_message from {author} to {recipient}]\n{text}",
                }
            ],
        }

    if itype == "reasoning":
        out: Dict[str, Any] = {"type": "reasoning", "summary": item.get("summary") or []}
        if item.get("content"):
            out["content"] = item["content"]
        if item.get("encrypted_content"):
            plan.note("input_reasoning_encrypted_stripped")
        return out

    if itype == "web_search_call":
        plan.note("input_web_search_call->note")
        action = item.get("action") or {}
        q = ""
        if isinstance(action, dict):
            q = str(action.get("query") or "")
            if not q and action.get("queries"):
                q = ", ".join(str(x) for x in action.get("queries") or [])
        return _note_message(f"[web_search_call] query: {q} status: {item.get('status') or ''}")

    if itype == "tool_search_call":
        plan.note("input_tool_search_call->note")
        args = item.get("arguments")
        if isinstance(args, dict):
            q = str(args.get("query") or "")
        else:
            q = str(args or "")
        return _note_message(f"[tool_search_call] query: {q}")

    if itype == "tool_search_output":
        plan.note("input_tool_search_output->note")
        names: List[str] = []
        for t in item.get("tools") or []:
            if not isinstance(t, dict):
                continue
            if t.get("type") == "namespace":
                subs = [str(s.get("name") or "") for s in (t.get("tools") or []) if isinstance(s, dict)]
                names.append(f"{t.get('name')}({', '.join(subs)})")
            else:
                names.append(str(t.get("name") or t.get("type") or ""))
        return _note_message(f"[tool_search_output] discovered tools: {'; '.join(names)}")

    if itype == "local_shell_call":
        plan.note("input_local_shell_call->note")
        action = item.get("action")
        return _note_message(f"[local_shell_call] {_dumps(action) if not isinstance(action, str) else action}")

    if itype == "local_shell_call_output":
        plan.note("input_local_shell_call_output->note")
        out_txt = item.get("output")
        if not isinstance(out_txt, str):
            out_txt = _dumps(out_txt)
        return _note_message(f"[local_shell_call_output] {out_txt}", role="user")

    if itype in ("compaction", "compaction_summary", "context_compaction"):
        plan.note(f"input_{itype}->note")
        txt = _content_to_text(item.get("content")) or str(item.get("summary") or "")
        return _note_message(f"[{itype}] {txt}", role="user")

    if itype == "image_generation_call":
        plan.note("input_image_generation_call->note")
        return _note_message("[image_generation_call] result omitted (not supported locally)")

    # Unknown / unsupported item type: never let Seppia 400 on it.
    plan.note(f"input_item_{itype or 'unknown'}->note")
    return _note_message(f"[{itype or 'item'}] {_dumps(item)}")


# --------------------------------------------------------------------------- request
def adapt_responses_request(body: Any) -> Tuple[Optional[Dict[str, Any]], ResponsesCompatPlan]:
    """Return (upstream_body, plan).  upstream_body is None when rejected."""
    plan = ResponsesCompatPlan()
    plan.is_responses = True
    if not isinstance(body, dict):
        return body, plan  # let upstream produce its own error

    if body.get("previous_response_id"):
        plan.rejected = (
            "'previous_response_id' is not supported by the local backend; "
            "pass the full conversation in 'input'"
        )
        return None, plan
    if body.get("background") is True:
        plan.rejected = "'background' mode is not supported by the local backend"
        return None, plan

    out = copy.deepcopy(body)

    if "tools" in out and isinstance(out.get("tools"), list):
        new_tools = _adapt_tools(out["tools"], plan)
        out["tools"] = new_tools

    inp = out.get("input")
    if isinstance(inp, list):
        out["input"] = [_adapt_input_item(it, plan) for it in inp]
    elif isinstance(inp, dict):
        out["input"] = [_adapt_input_item(inp, plan)]

    # Fields Seppia ignores or accepts as-is (store/include/prompt_cache_key/
    # reasoning/text/parallel_tool_calls/tool_choice) are left untouched.
    return out, plan


# --------------------------------------------------------------------------- response side
def extract_input_text(args_json: Any) -> Optional[str]:
    """Pull the freeform ``input`` string out of a function_call arguments JSON."""
    if isinstance(args_json, dict):
        obj = args_json
    elif isinstance(args_json, str):
        try:
            obj = json.loads(args_json)
        except Exception:
            return args_json  # not JSON: treat the raw text as the freeform input
    else:
        return None
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        v = obj.get("input")
        if isinstance(v, str):
            return v
        if len(obj) == 1:
            only = next(iter(obj.values()))
            if isinstance(only, str):
                return only
    return None


_INPUT_KEY_RE = re.compile(r'"input"\s*:\s*"')


class _JsonInputStream:
    """Incrementally decodes the JSON string value of the ``input`` key."""

    def __init__(self) -> None:
        self.raw = ""
        self.emitted = 0
        self.finished = False

    def feed(self, delta: str) -> str:
        self.raw += delta
        return self._advance(final=False)

    def finish(self) -> str:
        self.finished = True
        return self._advance(final=True)

    def _advance(self, final: bool) -> str:
        if final:
            text = extract_input_text(self.raw)
            if text is None:
                return ""
            if len(text) <= self.emitted:
                return ""
            delta = text[self.emitted:]
            self.emitted = len(text)
            return delta

        m = _INPUT_KEY_RE.search(self.raw)
        if not m:
            return ""
        start = m.end()
        # scan the JSON string literal for its terminating unescaped quote
        i = start
        end = -1
        n = len(self.raw)
        while i < n:
            ch = self.raw[i]
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                end = i
                break
            i += 1
        literal = self.raw[start:end] if end >= 0 else self.raw[start:]
        # Trim an incomplete trailing escape so json.loads can succeed.
        while literal:
            try:
                decoded = json.loads('"' + literal + '"')
                break
            except Exception:
                literal = literal[:-1]
        else:
            return ""
        if not isinstance(decoded, str):
            return ""
        if len(decoded) <= self.emitted:
            return ""
        delta = decoded[self.emitted:]
        self.emitted = len(decoded)
        return delta


def _rewrite_output_item(item: Any, plan: ResponsesCompatPlan, final_inputs: Optional[Dict[str, str]] = None) -> Any:
    if not isinstance(item, dict):
        return item
    if item.get("type") == "function_call" and item.get("name") in plan.custom_tool_names:
        item_id = str(item.get("id") or "")
        final = None
        if final_inputs is not None and item_id in final_inputs:
            final = final_inputs[item_id]
        if final is None:
            final = extract_input_text(item.get("arguments") or "")
            if final is None:
                final = str(item.get("arguments") or "")
        return {
            "id": item.get("id"),
            "type": "custom_tool_call",
            "status": item.get("status") or "completed",
            "call_id": item.get("call_id"),
            "name": item.get("name"),
            "input": final,
        }
    return item


def transform_response_json(obj: Any, plan: ResponsesCompatPlan) -> Any:
    """Non-streaming JSON response: rewrite custom-tool function_call items."""
    if not isinstance(obj, dict) or not plan.custom_tool_names:
        return obj
    out = copy.deepcopy(obj)
    if isinstance(out.get("output"), list):
        out["output"] = [_rewrite_output_item(it, plan) for it in out["output"]]
    return out


class ResponsesStreamAdapter:
    """Transforms an upstream Responses SSE byte stream for Codex.

    Bytes in -> bytes out; SSE frames are re-serialised one event at a time so
    arbitrary TCP chunk boundaries are safe.
    """

    def __init__(self, plan: ResponsesCompatPlan) -> None:
        self.plan = plan
        self.custom = set(plan.custom_tool_names)
        self._buf = ""
        self._items: Dict[str, Dict[str, Any]] = {}
        self._final: Dict[str, str] = {}
        self.events_in = 0
        self.events_out = 0
        self.rewritten = 0

    # -- public
    def feed(self, chunk: bytes) -> bytes:
        self._buf += chunk.decode("utf-8", "replace")
        return self._drain(final=False)

    def finish(self) -> bytes:
        return self._drain(final=True)

    # -- internals
    def _drain(self, final: bool) -> bytes:
        out: List[str] = []
        while True:
            idx = self._buf.find("\n\n")
            sep_len = 2
            idx2 = self._buf.find("\r\n\r\n")
            if idx2 >= 0 and (idx < 0 or idx2 < idx):
                idx, sep_len = idx2, 4
            if idx < 0:
                break
            block = self._buf[:idx]
            self._buf = self._buf[idx + sep_len:]
            out.extend(self._process_block(block))
        if final and self._buf.strip():
            out.extend(self._process_block(self._buf))
            self._buf = ""
        return "".join(out).encode("utf-8")

    def _process_block(self, block: str) -> List[str]:
        event: Optional[str] = None
        data_lines: List[str] = []
        for line in block.split("\n"):
            line = line.rstrip("\r")
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            return [block + "\n\n"] if block.strip() else []
        data_str = "\n".join(data_lines)
        try:
            obj = json.loads(data_str)
        except Exception:
            return [f"event: {event or 'message'}\ndata: {data_str}\n\n"]
        self.events_in += 1
        res = self._transform(obj)
        if res is None:
            return []
        self.events_out += 1
        return [f"event: {res[0]}\ndata: {_dumps(res[1])}\n\n"]

    def _transform(self, obj: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
        typ = str(obj.get("type") or "")

        if typ == "response.output_item.added":
            item = obj.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "function_call":
                item_id = str(item.get("id") or "")
                if item.get("name") in self.custom:
                    self._items[item_id] = {"custom": True, "stream": _JsonInputStream()}
                    new_item = {
                        "id": item.get("id"),
                        "type": "custom_tool_call",
                        "status": item.get("status") or "in_progress",
                        "call_id": item.get("call_id"),
                        "name": item.get("name"),
                        "input": "",
                    }
                    out = dict(obj)
                    out["item"] = new_item
                    self.rewritten += 1
                    return typ, out
                self._items[item_id] = {"custom": False}
            return typ, obj

        if typ == "response.function_call_arguments.delta":
            st = self._items.get(str(obj.get("item_id") or ""))
            if st and st.get("custom"):
                delta = st["stream"].feed(str(obj.get("delta") or ""))
                if not delta:
                    return None
                new = {
                    "type": "response.custom_tool_call_input.delta",
                    "item_id": obj.get("item_id"),
                    "output_index": obj.get("output_index"),
                    "delta": delta,
                }
                if "sequence_number" in obj:
                    new["sequence_number"] = obj["sequence_number"]
                self.rewritten += 1
                return "response.custom_tool_call_input.delta", new
            return typ, obj

        if typ == "response.function_call_arguments.done":
            st = self._items.get(str(obj.get("item_id") or ""))
            if st and st.get("custom"):
                rest = st["stream"].finish()
                final = extract_input_text(obj.get("arguments") or "")
                if final is None:
                    final = st["stream"].raw
                if len(final) < st["stream"].emitted:
                    final = final
                self._final[str(obj.get("item_id") or "")] = final
                new = {
                    "type": "response.custom_tool_call_input.done",
                    "item_id": obj.get("item_id"),
                    "output_index": obj.get("output_index"),
                    "input": final,
                }
                if "sequence_number" in obj:
                    new["sequence_number"] = obj["sequence_number"]
                self.rewritten += 1
                return "response.custom_tool_call_input.done", new
            return typ, obj

        if typ == "response.output_item.done":
            item = obj.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "function_call" and item.get("name") in self.custom:
                item_id = str(item.get("id") or "")
                final = self._final.get(item_id)
                if final is None:
                    final = extract_input_text(item.get("arguments") or "")
                if final is None:
                    final = str(item.get("arguments") or "")
                self._final[item_id] = final
                out = dict(obj)
                out["item"] = _rewrite_output_item(item, self.plan, self._final)
                self.rewritten += 1
                return typ, out
            return typ, obj

        if typ in ("response.completed", "response.incomplete", "response.failed"):
            resp = obj.get("response")
            if isinstance(resp, dict) and isinstance(resp.get("output"), list):
                new_resp = dict(resp)
                new_resp["output"] = [
                    _rewrite_output_item(it, self.plan, self._final) for it in resp["output"]
                ]
                out = dict(obj)
                out["response"] = new_resp
                return typ, out
            return typ, obj

        return typ, obj

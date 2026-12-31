#!/usr/bin/env python3
"""Reconstructed usage query API (19091 contract).

Origin: REIMPLEMENTED_FROM_API_CONTRACT (U05).

Endpoints implemented to match the live production API:
  GET /usage/health
  GET /usage/summary?range=7d&group_by=model

It reads the existing production usage.db in read-only mode.  /usage/stats is
intentionally left as 404 because the live service returns 404 for that path.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit


TIMEZONE_LABEL = "America/Chicago"
COVERAGE = {
    "recorded": "requests that reached the upstream dispatch and were proxied",
    "not_recorded": [
        "503 refusals answered before dispatch (GPU_LLM_LOADING, GPU_BUSY_VIDEO, GPU ownership reserved)",
        "light metadata endpoints (/v1/models, /health, /gate/*)",
        "Codex traffic via 57321 (Codex++ cloud relay, never touches 19000)",
    ],
}
NOTES = [
    "failed counts only proxied requests: status NULL (upstream error) or status >= 400. 503 refusals never reach begin(), so failed is lower than the number of failed client attempts.",
    "reconcile with GET /gate/status: stats.requests is every request the gate saw; stats.refused_loading + stats.refused_reserved + stats.refused_busy are NOT in usage_log. rows = requests - (those three) - light endpoints.",
    "alias is the client model before the gate rewrite (local-coder); model is the id the upstream response reported (qwen4-35b-256k).",
    "client bucket openai-python covers both Hermes and Open WebUI: their User-Agent is identical and neither sends X-LLM-Client.",
]

GROUP_COLUMNS = {
    "model": "model",
    "alias": "alias",
    "client": "client",
    "endpoint": "endpoint",
    "provider": "provider",
}


class UsageStore:
    def __init__(self, db_path: str):
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        uri = "file:" + self.db_path.replace("\\", "/") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.row_factory = sqlite3.Row
        return conn

    def health(self) -> Tuple[int, Dict[str, Any]]:
        if not Path(self.db_path).exists():
            return 200, {
                "ok": False,
                "db": self.db_path,
                "rows": 0,
                "enabled": False,
                "error": "database not found",
            }
        try:
            conn = self._connect()
            try:
                rows = int(conn.execute("SELECT COUNT(*) FROM usage_log").fetchone()[0])
            finally:
                conn.close()
            return 200, {"ok": True, "db": self.db_path, "rows": rows, "enabled": True}
        except Exception as e:
            return 200, {
                "ok": False,
                "db": self.db_path,
                "rows": 0,
                "enabled": False,
                "error": str(e),
            }

    def summary(self, range_str: str, group_by: str) -> Tuple[int, Dict[str, Any]]:
        range_str = (range_str or "7d").strip().lower()
        group_by = (group_by or "model").strip().lower()
        if group_by not in GROUP_COLUMNS:
            return 400, {
                "ok": False,
                "error": "invalid_group_by",
                "allowed": sorted(GROUP_COLUMNS),
            }
        until = time.time()
        if range_str == "all":
            since = 0.0
        else:
            m = re.fullmatch(r"(\d+)([smhdw])", range_str)
            if not m:
                return 400, {
                    "ok": False,
                    "error": "invalid_range",
                    "range": range_str,
                    "allowed": ["all", "24h", "7d", "30d", "<N>s|m|h|d|w"],
                }
            n = int(m.group(1))
            unit = m.group(2)
            mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
            since = until - n * mult
        if not Path(self.db_path).exists():
            return 503, {"ok": False, "error": "database_not_found", "db": self.db_path}
        col = GROUP_COLUMNS[group_by]
        try:
            conn = self._connect()
            try:
                totals = _aggregate(
                    conn,
                    f"SELECT * FROM usage_log WHERE ts >= ? AND ts <= ?",
                    (since, until),
                )
                rows = conn.execute(
                    f"""
                    SELECT {col} AS group_key, * FROM usage_log
                    WHERE ts >= ? AND ts <= ?
                    ORDER BY {col} ASC
                    """,
                    (since, until),
                ).fetchall()
            finally:
                conn.close()
        except Exception as e:
            return 503, {"ok": False, "error": "query_failed", "detail": str(e)}

        buckets: List[Dict[str, Any]] = []
        grouped: Dict[str, List[sqlite3.Row]] = {}
        for r in rows:
            k = r["group_key"]
            key = "" if k is None else str(k)
            grouped.setdefault(key, []).append(r)
        for key in sorted(grouped.keys()):
            agg = _aggregate_rows(grouped[key])
            b = {"key": key, group_by: key}
            b.update(agg)
            buckets.append(b)

        out = {
            "ok": True,
            "range": range_str,
            "since": since,
            "until": until,
            "group_by": group_by,
            "timezone": TIMEZONE_LABEL,
            "totals": totals,
            "buckets": buckets,
            "row_count": totals["requests"],
            "coverage": COVERAGE,
            "notes": NOTES,
        }
        return 200, out


def _aggregate(conn: sqlite3.Connection, sql: str, params: Tuple[Any, ...]) -> Dict[str, Any]:
    rows = conn.execute(sql, params).fetchall()
    return _aggregate_rows(rows)


def _aggregate_rows(rows: List[sqlite3.Row]) -> Dict[str, Any]:
    requests = len(rows)
    failed = 0
    fallbacks = 0
    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    cached_tokens = 0
    reasoning_tokens = 0
    missing_rows = 0
    estimated_rows = 0
    latencies: List[float] = []
    gen_tps_vals: List[float] = []
    for r in rows:
        status = r["status"]
        if status is None or int(status) >= 400:
            failed += 1
        fallbacks += int(r["fallback"] or 0)
        input_tokens += int(r["input_tokens"] or 0)
        output_tokens += int(r["output_tokens"] or 0)
        total_tokens += int(r["total_tokens"] or 0)
        cached_tokens += int(r["cached_tokens"] or 0)
        reasoning_tokens += int(r["reasoning_tokens"] or 0)
        if str(r["token_source"] or "") == "missing":
            missing_rows += 1
        if int(r["estimated"] or 0) != 0:
            estimated_rows += 1
        if r["latency_ms"] is not None:
            latencies.append(float(r["latency_ms"]))
        if r["gen_tps"] is not None:
            gen_tps_vals.append(float(r["gen_tps"]))
    return {
        "requests": requests,
        "failed": failed,
        "fallbacks": fallbacks,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cached_tokens": cached_tokens,
        "reasoning_tokens": reasoning_tokens,
        "missing_rows": missing_rows,
        "estimated_rows": estimated_rows,
        "cache_hit_rate": _ratio(cached_tokens, input_tokens, 4),
        "reasoning_ratio": _ratio(reasoning_tokens, output_tokens, 4),
        "input_share": _ratio(input_tokens, total_tokens, 4),
        "avg_latency_ms": _avg(latencies, 1),
        "p95_latency_ms": _p95(latencies, 1),
        "avg_gen_tps": _avg(gen_tps_vals, 3),
        "p95_gen_tps": _p95(gen_tps_vals, 3),
    }


def _ratio(num: float, den: float, nd: int) -> Optional[float]:
    if not den:
        return None
    return round(float(num) / float(den), nd)


def _avg(vals: List[float], nd: int) -> Optional[float]:
    if not vals:
        return None
    return round(sum(vals) / len(vals), nd)


def _p95(vals: List[float], nd: int) -> Optional[float]:
    if not vals:
        return None
    a = sorted(vals)
    # Matches the live 19091 implementation: nearest-rank with round((n-1)*p).
    idx = int(round((len(a) - 1) * 0.95))
    idx = max(0, min(len(a) - 1, idx))
    return round(float(a[idx]), nd)


class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def make_handler(store: UsageStore):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "UsageAPI-Reconstructed/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, status: int, obj: Any) -> None:
            body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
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

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            path = parts.path
            qs = parse_qs(parts.query)
            if path == "/usage/health":
                code, obj = store.health()
                self._send(code, obj)
                return
            if path == "/usage/summary":
                range_str = (qs.get("range") or ["7d"])[0]
                group_by = (qs.get("group_by") or ["model"])[0]
                code, obj = store.summary(range_str, group_by)
                self._send(code, obj)
                return
            if path in ("/health", "/healthz"):
                self._send(200, {"ok": True})
                return
            self._send(404, {"ok": False, "error": "not_found", "path": path})

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description="Reconstructed usage query API")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=19091)
    ap.add_argument("--db", required=True)
    args = ap.parse_args()
    store = UsageStore(args.db)
    srv = _ReuseThreadingHTTPServer((args.host, args.port), make_handler(store))
    print(
        f"usage_api up: http://{args.host}:{args.port} db={args.db}",
        flush=True,
    )
    try:
        srv.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

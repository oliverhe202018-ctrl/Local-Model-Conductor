from __future__ import annotations

import json
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional


USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_log (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  ts              REAL    NOT NULL,
  ts_end          REAL,
  model           TEXT    NOT NULL DEFAULT '',
  alias           TEXT    NOT NULL DEFAULT '',
  provider        TEXT    NOT NULL DEFAULT 'local',
  client          TEXT    NOT NULL DEFAULT 'unknown',
  endpoint        TEXT    NOT NULL DEFAULT '',
  stream          INTEGER NOT NULL DEFAULT 0,
  status          INTEGER,
  input_tokens    INTEGER,
  output_tokens   INTEGER,
  total_tokens    INTEGER,
  cached_tokens   INTEGER,
  reasoning_tokens INTEGER,
  prompt_tps      REAL,
  gen_tps         REAL,
  ttft_ms         INTEGER,
  latency_ms      INTEGER,
  fallback        INTEGER NOT NULL DEFAULT 0,
  token_source    TEXT    NOT NULL DEFAULT 'missing',
  estimated       INTEGER NOT NULL DEFAULT 0,
  error           TEXT    NOT NULL DEFAULT '',
  rid             TEXT    NOT NULL DEFAULT ''
);
"""


INSERT_SQL = """
INSERT INTO usage_log (
  ts, ts_end, model, alias, provider, client, endpoint, stream, status,
  input_tokens, output_tokens, total_tokens, cached_tokens,
  reasoning_tokens, prompt_tps, gen_tps, ttft_ms, latency_ms,
  fallback, token_source, estimated, error, rid
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


class UsageRecorder:
    """Best-effort OpenAI usage recorder writing the production usage_log schema.

    The gate records requests that reached upstream dispatch.  Metadata/health
    requests and pre-dispatch 503 refusals are not written, matching the
    production usage_api coverage notes.

    Writes are handed to a single background writer thread which drains the
    queue and commits in batches.  Request handlers never block on SQLite
    commit/fsync latency (measured 0.3-1.9 s per synchronous commit on a busy
    Windows volume, which stalled response threads and starved concurrent
    agents).  WAL + synchronous=NORMAL keeps commits durable across process
    crashes; only an OS crash / power loss can lose the last batch.
    """

    def __init__(self, db_path: Optional[str], enabled: bool = True, queue_max: int = 20000):
        self.db_path = str(db_path) if db_path else ""
        self.enabled = bool(enabled and self.db_path)
        self._lock = threading.Lock()
        self.last_error = ""
        self._conn: Optional[sqlite3.Connection] = None
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=max(100, int(queue_max)))
        self._thread: Optional[threading.Thread] = None
        self._stop = False
        self.written = 0
        self.dropped = 0
        if self.enabled:
            try:
                p = Path(self.db_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
                conn.execute("PRAGMA busy_timeout=5000")
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                except sqlite3.Error:
                    pass
                try:
                    conn.execute("PRAGMA synchronous=NORMAL")
                except sqlite3.Error:
                    pass
                conn.executescript(USAGE_SCHEMA)
                conn.commit()
                self._conn = conn
            except Exception as e:
                self.enabled = False
                self.last_error = str(e)
        if self.enabled:
            self._thread = threading.Thread(target=self._writer_loop, name="usage-writer", daemon=True)
            self._thread.start()

    # ------------------------------------------------------------------ writer
    def _writer_loop(self) -> None:
        while True:
            try:
                row = self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._stop:
                    break
                continue
            if row is None:
                break
            batch = [row]
            stop_after = False
            while len(batch) < 500:
                try:
                    nxt = self._queue.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    stop_after = True
                    break
                batch.append(nxt)
            try:
                t0 = time.perf_counter()
                with self._lock:
                    if self._conn is None:
                        break
                    self._conn.executemany(INSERT_SQL, batch)
                    self._conn.commit()
                dt = time.perf_counter() - t0
                self.written += len(batch)
                if dt > 0.5:
                    print(
                        f"[usage] slow batch write n={len(batch)} dt={dt:.3f}s queued={self._queue.qsize()}",
                        flush=True,
                    )
            except Exception as e:
                self.last_error = str(e)
                print(f"[usage] record error: {e!r}", flush=True)
            if stop_after:
                break

    def close(self, timeout: float = 5.0) -> None:
        self._stop = True
        try:
            self._queue.put_nowait(None)
        except Exception:
            pass
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        try:
            with self._lock:
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
        except Exception:
            pass

    def record(
        self,
        *,
        ts: float,
        ts_end: float,
        alias: str,
        model: str,
        client: str,
        endpoint: str,
        stream: bool,
        status: Optional[int],
        usage: Optional[Dict[str, Any]],
        ttft_ms: Optional[int],
        latency_ms: int,
        error: str,
        rid: str,
    ) -> None:
        if not self.enabled:
            return
        u = usage or {}
        input_tokens = _int_or_none(u.get("prompt_tokens", u.get("input_tokens")))
        output_tokens = _int_or_none(u.get("completion_tokens", u.get("output_tokens")))
        total_tokens = _int_or_none(u.get("total_tokens"))
        if total_tokens is None and (input_tokens is not None or output_tokens is not None):
            total_tokens = (input_tokens or 0) + (output_tokens or 0)
        cached = None
        if isinstance(u.get("prompt_tokens_details"), dict):
            cached = _int_or_none(u["prompt_tokens_details"].get("cached_tokens"))
        if cached is None:
            cached = _int_or_none(u.get("cached_tokens"))
        reasoning = None
        if isinstance(u.get("completion_tokens_details"), dict):
            reasoning = _int_or_none(u["completion_tokens_details"].get("reasoning_tokens"))
        if reasoning is None:
            reasoning = _int_or_none(u.get("reasoning_tokens"))
        token_source = "usage" if (input_tokens is not None or output_tokens is not None) else "missing"
        gen_tps = None
        if output_tokens and latency_ms and latency_ms > 0:
            gen_tps = round(float(output_tokens) / (latency_ms / 1000.0), 3)
        prompt_tps = None
        if input_tokens and latency_ms and latency_ms > 0:
            prompt_tps = round(float(input_tokens) / (latency_ms / 1000.0), 3)
        row = (
            float(ts),
            float(ts_end),
            model or "",
            alias or "",
            "local",
            client or "unknown",
            endpoint or "",
            1 if stream else 0,
            status,
            input_tokens,
            output_tokens,
            total_tokens,
            cached,
            reasoning,
            prompt_tps,
            gen_tps,
            ttft_ms,
            int(latency_ms),
            0,
            token_source,
            0,
            error or "",
            rid or "",
        )
        try:
            self._queue.put_nowait(row)
        except queue.Full:
            self.dropped += 1
            self.last_error = "usage queue full"


def _int_or_none(v: Any) -> Optional[int]:
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def extract_usage_from_body(body: bytes, stream: bool) -> tuple[Optional[Dict[str, Any]], str]:
    """Return (usage_dict, response_model) from a JSON or SSE response body."""
    if not body:
        return None, ""
    if not stream:
        try:
            obj = json.loads(body.decode("utf-8", "replace"))
            return obj.get("usage"), str(obj.get("model") or "")
        except Exception:
            return None, ""
    usage = None
    model = ""
    text = body.decode("utf-8", "replace")
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if isinstance(obj, dict):
            if obj.get("usage"):
                usage = obj.get("usage")
            if obj.get("model"):
                model = str(obj.get("model"))
    return usage, model

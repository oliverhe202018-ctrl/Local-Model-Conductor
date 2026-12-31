"""REIMPLEMENTED_FROM_API_CONTRACT (U05), extended in U05.1.

Not original production source.  U05.1 additions: write-failure retry/backoff,
fatal reconnect, backlog/dead-letter metrics, and graceful close flush report.
"""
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

    U05.1 hardening:
      * write failures are caught, counted (write_errors / write_retries) and
        retried with backoff; rows are kept in a bounded pending buffer and
        flushed on the next loop so a transient SQLite lock does not lose data;
      * a broken connection (closed / missing table / I/O error) is reopened
        and the schema re-applied before the retry;
      * queue depth is tracked (queue_size / max_queue_seen / backlog_events)
        and exposed through snapshot() -> /gate/health .recorder;
      * close() drains the queue to disk, commits, closes and returns a
        close_report (written / pending / dropped / flushed_rows) so shutdown
        persistence can be verified.
    """

    def __init__(
        self,
        db_path: Optional[str],
        enabled: bool = True,
        queue_max: int = 20000,
        max_retries: int = 3,
        retry_backoff_s: float = 0.25,
        pending_max: int = 5000,
        busy_timeout_ms: int = 5000,
    ):
        self.db_path = str(db_path) if db_path else ""
        self.enabled = bool(enabled and self.db_path)
        self._lock = threading.Lock()
        self.last_error = ""
        self._conn: Optional[sqlite3.Connection] = None
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=max(100, int(queue_max)))
        self.queue_max = max(100, int(queue_max))
        self._thread: Optional[threading.Thread] = None
        self._stop = False
        self.closed = False
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))
        self.pending_max = max(100, int(pending_max))
        self.busy_timeout_ms = max(1, int(busy_timeout_ms))
        self.written = 0
        self.dropped = 0
        self.write_errors = 0
        self.write_retries = 0
        self.reconnects = 0
        self.dead_letters = 0
        self.max_queue_seen = 0
        self.backlog_events = 0
        self.last_write_ok_at = 0.0
        self._pending: list = []
        self.close_report: Dict[str, Any] = {}
        if self.enabled:
            try:
                p = Path(self.db_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                self._conn = self._open_conn()
            except Exception as e:
                self.enabled = False
                self.last_error = str(e)
        if self.enabled:
            self._thread = threading.Thread(target=self._writer_loop, name="usage-writer", daemon=True)
            self._thread.start()

    # ------------------------------------------------------------------ connection
    def _open_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=max(0.05, self.busy_timeout_ms / 1000.0), check_same_thread=False)
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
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
        return conn

    def _reconnect(self) -> bool:
        try:
            with self._lock:
                if self._conn is not None:
                    try:
                        self._conn.close()
                    except Exception:
                        pass
                    self._conn = None
                self._conn = self._open_conn()
                self.reconnects += 1
                return True
        except Exception as e:
            self.last_error = f"reconnect failed: {type(e).__name__}: {e}"
            return False

    def _is_fatal_conn_error(self, exc: BaseException) -> bool:
        msg = str(exc).lower()
        return any(
            k in msg
            for k in (
                "closed",
                "no such table",
                "malformed",
                "unable to open",
                "disk i/o",
                "readonly",
                "read-only",
                "file is not a database",
                "cannot operate on a closed",
            )
        )

    # ------------------------------------------------------------------ writer
    def _write_batch(self, batch: list) -> None:
        """Write rows with retries; failed rows stay in self._pending."""
        rows = list(self._pending) + list(batch)
        if not rows:
            return
        attempt = 0
        while True:
            try:
                t0 = time.perf_counter()
                with self._lock:
                    if self._conn is None:
                        raise sqlite3.ProgrammingError("connection is closed")
                    self._conn.executemany(INSERT_SQL, rows)
                    self._conn.commit()
                dt = time.perf_counter() - t0
                self.written += len(rows)
                self._pending = []
                self.last_write_ok_at = time.time()
                if dt > 0.5:
                    print(
                        f"[usage] slow batch write n={len(rows)} dt={dt:.3f}s queued={self._queue.qsize()}",
                        flush=True,
                    )
                return
            except Exception as e:
                attempt += 1
                self.write_errors += 1
                self.last_error = f"{type(e).__name__}: {e}"
                try:
                    with self._lock:
                        if self._conn is not None:
                            self._conn.rollback()
                except Exception:
                    pass
                if attempt <= self.max_retries:
                    self.write_retries += 1
                    if self._is_fatal_conn_error(e):
                        self._reconnect()
                    if self.retry_backoff_s > 0:
                        time.sleep(self.retry_backoff_s * attempt)
                    continue
                # Still failing after retries: keep rows for a later attempt,
                # bounded so memory cannot grow without limit.
                if len(rows) > self.pending_max:
                    overflow = len(rows) - self.pending_max
                    self.dead_letters += overflow
                    self.dropped += overflow
                    rows = rows[-self.pending_max:]
                self._pending = rows
                print(
                    f"[usage] record error: {e!r} pending={len(self._pending)} "
                    f"errors={self.write_errors} queued={self._queue.qsize()}",
                    flush=True,
                )
                return

    def _writer_loop(self) -> None:
        while True:
            try:
                row = self._queue.get(timeout=0.2)
            except queue.Empty:
                if self._pending:
                    self._write_batch([])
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
            self._write_batch(batch)
            if stop_after:
                break
        # Drain anything left after the sentinel (normal shutdown).
        leftover: list = []
        while True:
            try:
                nxt = self._queue.get_nowait()
            except queue.Empty:
                break
            if nxt is not None:
                leftover.append(nxt)
        if leftover or self._pending:
            self._write_batch(leftover)

    def close(self, timeout: float = 5.0) -> Dict[str, Any]:
        """Drain the queue to disk, commit and close.  Returns a close report."""
        if self.closed:
            return dict(self.close_report)
        self._stop = True
        try:
            self._queue.put_nowait(None)
        except Exception:
            pass
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        if t is not None and t.is_alive():
            # Writer is stuck (e.g. SQLite busy).  Do one synchronous final
            # drain on this thread so shutdown still persists what it can.
            final_rows: list = []
            while True:
                try:
                    nxt = self._queue.get_nowait()
                except queue.Empty:
                    break
                if nxt is not None:
                    final_rows.append(nxt)
            if final_rows:
                try:
                    with self._lock:
                        if self._conn is not None:
                            self._conn.executemany(INSERT_SQL, final_rows)
                            self._conn.commit()
                            self.written += len(final_rows)
                except Exception as e:
                    self.write_errors += 1
                    self.last_error = f"close drain failed: {type(e).__name__}: {e}"
        try:
            with self._lock:
                if self._conn is not None:
                    try:
                        self._conn.commit()
                    except Exception:
                        pass
                    self._conn.close()
                    self._conn = None
        except Exception:
            pass
        self.closed = True
        self.close_report = {
            "ok": not self._pending,
            "written": self.written,
            "pending": len(self._pending),
            "dropped": self.dropped,
            "write_errors": self.write_errors,
            "write_retries": self.write_retries,
            "reconnects": self.reconnects,
            "queue_remaining": self._queue.qsize(),
            "last_error": self.last_error,
            "thread_alive": bool(t is not None and t.is_alive()),
        }
        return dict(self.close_report)

    def snapshot(self) -> Dict[str, Any]:
        """Cheap, lock-free health snapshot for /gate/health .recorder."""
        try:
            qsize = self._queue.qsize()
        except Exception:
            qsize = -1
        return {
            "enabled": self.enabled,
            "closed": self.closed,
            "queue_size": qsize,
            "queue_max": self.queue_max,
            "max_queue_seen": self.max_queue_seen,
            "backlog_events": self.backlog_events,
            "written": self.written,
            "pending": len(self._pending),
            "dropped": self.dropped,
            "dead_letters": self.dead_letters,
            "write_errors": self.write_errors,
            "write_retries": self.write_retries,
            "reconnects": self.reconnects,
            "last_error": self.last_error,
            "last_write_ok_at": self.last_write_ok_at,
            "thread_alive": bool(self._thread is not None and self._thread.is_alive()),
        }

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
            qs = self._queue.qsize()
            if qs > self.max_queue_seen:
                self.max_queue_seen = qs
            if qs >= int(self.queue_max * 0.8):
                self.backlog_events += 1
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

"""Event bus: one stream feeds the JSONL audit trail, SQLite state and the dashboard."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Settings
from .schemas import RunEvent

THREAD_STATUSES = frozenset({"awaiting_sender", "confirmed", "rescheduling", "closed"})


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_hash(prev_hash: str, record: dict[str, Any]) -> str:
    return sha256_hex(prev_hash + canonical(record))


class StateStore:
    """SQLite: run state, audit events, idempotency, budgets, cursors and deferred items."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._migrate()

    def _migrate(self) -> None:
        with self._lock, self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    run_id TEXT NOT NULL, seq INTEGER NOT NULL, ts TEXT NOT NULL,
                    step_id TEXT, type TEXT NOT NULL, payload TEXT, cost_usd REAL DEFAULT 0,
                    hash TEXT NOT NULL, prev_hash TEXT NOT NULL, record TEXT NOT NULL,
                    PRIMARY KEY (run_id, seq)
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY, message_id TEXT, outcome TEXT,
                    started_at TEXT, ended_at TEXT, decision TEXT,
                    tool_calls INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0,
                    human_interventions INTEGER DEFAULT 0, minutes_saved REAL DEFAULT 0,
                    summary TEXT
                );
                CREATE TABLE IF NOT EXISTS idempotency (
                    key TEXT PRIMARY KEY, tool TEXT, result TEXT, created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS seen_messages (
                    message_id TEXT PRIMARY KEY, first_seen TEXT
                );
                CREATE TABLE IF NOT EXISTS watch_cursors (
                    name TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS window_counters (
                    name TEXT NOT NULL, ts REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS totals (name TEXT PRIMARY KEY, value REAL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS deferred_items (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                    payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL, resolved_at TEXT
                );
                CREATE TABLE IF NOT EXISTS thread_state (
                    thread_id TEXT PRIMARY KEY, run_id TEXT, status TEXT, payload TEXT, updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS sender_preferences (
                    sender TEXT PRIMARY KEY, duration_min INTEGER NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scheduled_jobs (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, due_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', payload TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, last_error TEXT
                );
                CREATE INDEX IF NOT EXISTS scheduled_jobs_due
                    ON scheduled_jobs(status, due_at);
                CREATE INDEX IF NOT EXISTS events_ts
                    ON events(ts);
                CREATE TABLE IF NOT EXISTS triage_records (
                    message_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, category TEXT NOT NULL,
                    action TEXT NOT NULL, outcome TEXT NOT NULL, created_at TEXT NOT NULL
                );
                """
            )
            self.conn.execute(
                "UPDATE thread_state SET status = CASE status "
                "WHEN 'proposed' THEN 'awaiting_sender' "
                "WHEN 'clarifying' THEN 'awaiting_sender' "
                "WHEN 'booked' THEN 'confirmed' "
                "WHEN 'deferred' THEN 'closed' ELSE status END"
            )

    # -- events --------------------------------------------------------
    @property
    def lock(self):
        """Re-entrant store lock. Hold it across any read-modify-write (seq/hash, index)."""
        return self._lock

    def next_seq(self, run_id: str) -> int:
        with self._lock:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS s FROM events WHERE run_id = ?", (run_id,)
            ).fetchone()
        return int(row["s"]) + 1

    def last_hash(self, run_id: str) -> str:
        with self._lock:
            row = self.conn.execute(
                "SELECT hash FROM events WHERE run_id = ? ORDER BY seq DESC LIMIT 1", (run_id,)
            ).fetchone()
        return row["hash"] if row else "0" * 64

    def insert_event(self, event: RunEvent) -> None:
        record = event.model_dump(mode="json")
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO events (run_id, seq, ts, step_id, type, payload, cost_usd,"
                " hash, prev_hash, record) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    event.run_id,
                    event.seq,
                    event.ts,
                    event.step_id,
                    event.type,
                    canonical(event.payload),
                    event.cost_usd,
                    event.hash,
                    event.prev_hash,
                    canonical(record),
                ),
            )

    def events(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT record FROM events WHERE run_id = ? ORDER BY seq", (run_id,)
            ).fetchall()
        return [json.loads(row["record"]) for row in rows]

    def recent_event_timestamps(self, seconds: int) -> list[str]:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(
            timespec="milliseconds"
        ).replace("+00:00", "Z")
        with self._lock:
            rows = self.conn.execute(
                "SELECT ts FROM events WHERE ts >= ? ORDER BY ts", (cutoff,)
            ).fetchall()
        return [row["ts"] for row in rows]

    # -- runs ----------------------------------------------------------
    def start_run(self, run_id: str, message_id: str, started_at: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO runs (run_id, message_id, started_at, tool_calls, cost_usd,"
                " human_interventions) VALUES (?,?,?,0,0,0)",
                (run_id, message_id, started_at),
            )

    def finish_run(self, run_id: str, **fields: Any) -> None:
        allowed = {
            "outcome",
            "ended_at",
            "decision",
            "tool_calls",
            "cost_usd",
            "human_interventions",
            "minutes_saved",
            "summary",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        assignments = ", ".join(f"{key} = ?" for key in updates)
        values = [
            value if isinstance(value, (int, float, str)) or value is None else canonical(value)
            for value in updates.values()
        ]
        with self._lock, self.conn:
            self.conn.execute(
                f"UPDATE runs SET {assignments} WHERE run_id = ?",
                (*values, run_id),
            )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def autonomy_metrics(self) -> dict[str, int]:
        with self._lock:
            row = self.conn.execute(
                "SELECT COUNT(*) AS runs, "
                "COALESCE(SUM(tool_calls), 0) AS tool_calls, "
                "COALESCE(SUM(human_interventions), 0) AS human_interventions, "
                "COALESCE(SUM(CASE WHEN COALESCE(human_interventions, 0) = 0 "
                "THEN 1 ELSE 0 END), 0) AS autonomous_runs FROM runs"
            ).fetchone()
        return {key: int(row[key]) for key in row.keys()}

    def bump_run_tool_calls(self, run_id: str) -> int:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE runs SET tool_calls = COALESCE(tool_calls, 0) + 1 WHERE run_id = ?",
                (run_id,),
            )
            row = self.conn.execute(
                "SELECT tool_calls FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return int(row["tool_calls"]) if row else 0

    def run_tool_calls(self, run_id: str) -> int:
        with self._lock:
            row = self.conn.execute(
                "SELECT COALESCE(tool_calls, 0) AS c FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return int(row["c"]) if row else 0

    # -- idempotency ---------------------------------------------------
    def get_idempotent(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT result FROM idempotency WHERE key = ?", (key,)
            ).fetchone()
        return json.loads(row["result"]) if row else None

    def put_idempotent(self, key: str, tool: str, result: dict[str, Any]) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO idempotency (key, tool, result, created_at) VALUES (?,?,?,?)",
                (key, tool, canonical(result), now_iso()),
            )

    # -- dedupe --------------------------------------------------------
    def mark_seen(self, message_id: str) -> bool:
        """Return True the first time a Message-ID is seen."""
        with self._lock, self.conn:
            try:
                self.conn.execute(
                    "INSERT INTO seen_messages (message_id, first_seen) VALUES (?,?)",
                    (message_id, now_iso()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def get_watch_cursor(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM watch_cursors WHERE name = ?", (name,)
            ).fetchone()
        return json.loads(row["value"]) if row else None

    def set_watch_cursor(self, name: str, value: dict[str, Any]) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO watch_cursors (name, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (name, canonical(value), now_iso()),
            )

    def schedule_job(
        self, job_id: str, kind: str, due_at: str, payload: dict[str, Any]
    ) -> bool:
        now = now_iso()
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO scheduled_jobs "
                "(id,kind,due_at,status,payload,attempts,created_at,updated_at) "
                "VALUES (?,?,?,'pending',?,0,?,?)",
                (job_id, kind, due_at, canonical(payload), now, now),
            )
        return cursor.rowcount == 1

    def list_due_jobs(self, now: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM scheduled_jobs WHERE status='pending' AND due_at<=? "
                "ORDER BY due_at,id LIMIT ?",
                (now, limit),
            ).fetchall()
        return [self._job_row(row) for row in rows]

    def claim_job(self, job_id: str) -> dict[str, Any] | None:
        now = now_iso()
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE scheduled_jobs SET status='running', attempts=attempts+1, updated_at=? "
                "WHERE id=? AND status='pending'",
                (now, job_id),
            )
            if cursor.rowcount != 1:
                return None
            row = self.conn.execute(
                "SELECT * FROM scheduled_jobs WHERE id=?", (job_id,)
            ).fetchone()
        return self._job_row(row) if row else None

    def get_scheduled_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM scheduled_jobs WHERE id=?", (job_id,)
            ).fetchone()
        return self._job_row(row) if row else None

    def finish_job(self, job_id: str, status: str, error: str | None = None) -> None:
        if status not in {"done", "failed", "cancelled"}:
            raise ValueError(f"invalid terminal scheduled-job status: {status}")
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE scheduled_jobs SET status=?,last_error=?,updated_at=? "
                "WHERE id=? AND status='running'",
                (status, error, now_iso(), job_id),
            )

    def cancel_thread_jobs(
        self, thread_id: str, kinds: tuple[str, ...] = ()
    ) -> int:
        cancelled = 0
        with self._lock, self.conn:
            rows = self.conn.execute(
                "SELECT id,kind,payload FROM scheduled_jobs WHERE status IN ('pending','running')"
            ).fetchall()
            for row in rows:
                if (
                    json.loads(row["payload"]).get("thread_id") == thread_id
                    and (not kinds or row["kind"] in kinds)
                ):
                    self.conn.execute(
                        "UPDATE scheduled_jobs SET status='cancelled',last_error='thread received a reply',"
                        "updated_at=? WHERE id=? AND status IN ('pending','running')",
                        (now_iso(), row["id"]),
                    )
                    cancelled += 1
        return cancelled

    def list_scheduled_jobs(
        self, statuses: tuple[str, ...] = (), limit: int = 100
    ) -> list[dict[str, Any]]:
        with self._lock:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = self.conn.execute(
                    f"SELECT * FROM scheduled_jobs WHERE status IN ({placeholders}) "
                    "ORDER BY updated_at DESC,id LIMIT ?",
                    (*statuses, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM scheduled_jobs ORDER BY updated_at DESC,id LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._job_row(row) for row in rows]

    def fail_interrupted_jobs(self, older_than: str) -> int:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE scheduled_jobs SET status='failed',last_error='interrupted before completion',"
                "updated_at=? WHERE status='running' AND updated_at<?",
                (now_iso(), older_than),
            )
        return cursor.rowcount

    @staticmethod
    def _job_row(row: sqlite3.Row) -> dict[str, Any]:
        job = dict(row)
        job["payload"] = json.loads(job["payload"])
        return job

    def record_triage(
        self, message_id: str, run_id: str, category: str, action: str, outcome: str
    ) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO triage_records "
                "(message_id,run_id,category,action,outcome,created_at) VALUES (?,?,?,?,?,?)",
                (message_id, run_id, category, action, outcome, now_iso()),
            )

    def list_triage(self, start: str, end: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM triage_records WHERE created_at>=? AND created_at<? "
                "ORDER BY created_at",
                (start, end),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_thread_states(
        self, statuses: tuple[str, ...] = (), limit: int = 100
    ) -> list[dict[str, Any]]:
        with self._lock:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = self.conn.execute(
                    f"SELECT * FROM thread_state WHERE status IN ({placeholders}) "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (*statuses, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM thread_state ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            items.append(item)
        return items

    # -- counters ------------------------------------------------------
    def hit(self, name: str, at: float | None = None) -> None:
        import time as _time

        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO window_counters (name, ts) VALUES (?,?)", (name, at or _time.time())
            )

    def hits_since(self, name: str, seconds: float) -> int:
        import time as _time

        cutoff = _time.time() - seconds
        with self._lock:
            row = self.conn.execute(
                "SELECT COUNT(*) AS c FROM window_counters WHERE name = ? AND ts >= ?",
                (name, cutoff),
            ).fetchone()
        return int(row["c"])

    def bump_total(self, name: str, amount: float = 1.0) -> float:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO totals (name, value) VALUES (?, ?)"
                " ON CONFLICT(name) DO UPDATE SET value = value + ?",
                (name, amount, amount),
            )
            row = self.conn.execute("SELECT value FROM totals WHERE name = ?", (name,)).fetchone()
        return float(row["value"]) if row else amount

    def total(self, name: str) -> float:
        with self._lock:
            row = self.conn.execute("SELECT value FROM totals WHERE name = ?", (name,)).fetchone()
        return float(row["value"]) if row else 0.0

    # -- deferred owner attention -------------------------------------
    def add_deferred_item(
        self, item_id: str, run_id: str, thread_id: str, payload: dict[str, Any]
    ) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO deferred_items (id, run_id, thread_id, payload, status, created_at)"
                " VALUES (?,?,?,?,'open',?)",
                (item_id, run_id, thread_id, canonical(payload), now_iso()),
            )

    def update_deferred_item(self, item_id: str, payload: dict[str, Any]) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE deferred_items SET payload=? WHERE id=? AND status='open'",
                (canonical(payload), item_id),
            )

    def list_deferred_items(self, status: str = "open") -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM deferred_items WHERE status = ? ORDER BY created_at", (status,)
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            out.append(item)
        return out

    def resolve_deferred_item(self, item_id: str) -> bool:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE deferred_items SET status='resolved', resolved_at=? "
                "WHERE id=? AND status='open'",
                (now_iso(), item_id),
            )
        return cursor.rowcount == 1

    # -- thread state --------------------------------------------------
    def set_thread_state(self, thread_id: str, run_id: str, status: str, payload: dict[str, Any]) -> None:
        if status not in THREAD_STATUSES:
            raise ValueError(f"invalid thread status: {status}")
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO thread_state (thread_id, run_id, status, payload, updated_at)"
                " VALUES (?,?,?,?,?)",
                (thread_id, run_id, status, canonical(payload), now_iso()),
            )

    def get_thread_state(self, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM thread_state WHERE thread_id = ?", (thread_id,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["payload"] = json.loads(item["payload"])
        return item

    # -- bounded sender preference memory -----------------------------
    def set_sender_preference(self, sender: str, duration_min: int) -> None:
        normalized = sender.strip().lower()
        if (
            normalized.count("@") != 1
            or any(character.isspace() for character in normalized)
            or not 1 <= len(normalized) <= 320
        ):
            raise ValueError("sender preference requires a valid sender address")
        if not 15 <= duration_min <= 180:
            raise ValueError("sender preference duration must be between 15 and 180 minutes")
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO sender_preferences (sender, duration_min, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(sender) DO UPDATE SET duration_min=excluded.duration_min, "
                "updated_at=excluded.updated_at",
                (normalized, duration_min, now_iso()),
            )
            self.conn.execute(
                "DELETE FROM sender_preferences WHERE sender NOT IN "
                "(SELECT sender FROM sender_preferences ORDER BY updated_at DESC LIMIT 100)"
            )

    def get_sender_preference(self, sender: str) -> int | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT duration_min FROM sender_preferences WHERE sender = ?",
                (sender.strip().lower(),),
            ).fetchone()
        return int(row["duration_min"]) if row else None

    def forget_sender_preference(self, sender: str) -> bool:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "DELETE FROM sender_preferences WHERE sender = ?",
                (sender.strip().lower(),),
            )
        return cursor.rowcount == 1


class EventBus:
    """Append-only, hash-chained event stream with fan-out to dashboard subscribers."""

    def __init__(self, settings: Settings, store: StateStore | None = None):
        self.settings = settings
        self.store = store or StateStore(settings.database_path)
        settings.traces_dir.mkdir(parents=True, exist_ok=True)
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._index_hash = self._load_index_hash()

    # -- audit trail ---------------------------------------------------
    def _run_path(self, run_id: str) -> Path:
        return self.settings.traces_dir / f"{run_id}.jsonl"

    @property
    def index_path(self) -> Path:
        return self.settings.traces_dir / "index.jsonl"

    def _load_index_hash(self) -> str:
        path = self.index_path
        if not path.is_file():
            return "0" * 64
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if not lines:
            return "0" * 64
        return json.loads(lines[-1]).get("hash", "0" * 64)

    def emit(
        self,
        run_id: str,
        step_id: str,
        type: str,
        payload: dict[str, Any] | None = None,
        cost_usd: float = 0.0,
        parent_id: str | None = None,
    ) -> RunEvent:
        # Allocating seq + prev_hash, inserting and appending to JSONL is one critical section:
        # two emits for the same run would otherwise claim the same seq and fork the hash chain.
        with self.store.lock:
            seq = self.store.next_seq(run_id)
            prev_hash = self.store.last_hash(run_id)
            record = {
                "seq": seq,
                "ts": now_iso(),
                "run_id": run_id,
                "step_id": step_id,
                "parent_id": parent_id,
                "type": type,
                "payload": payload or {},
                "cost_usd": round(float(cost_usd), 6),
            }
            digest = compute_hash(prev_hash, record)
            event = RunEvent(**record, prev_hash=prev_hash, hash=digest)
            self.store.insert_event(event)
            with self._run_path(run_id).open("a", encoding="utf-8") as handle:
                handle.write(canonical(event.model_dump(mode="json")) + "\n")
        self._publish(event.model_dump(mode="json"))
        return event

    def append_run_summary(self, summary: dict[str, Any]) -> None:
        # Same race as emit(): read the tail hash, chain and append under one lock.
        with self.store.lock:
            prev = self._index_hash
            record = {"ts": now_iso(), **summary}
            digest = compute_hash(prev, record)
            line = {**record, "prev_hash": prev, "hash": digest}
            with self.index_path.open("a", encoding="utf-8") as handle:
                handle.write(canonical(line) + "\n")
            self._index_hash = digest
        self._publish({"type": "run_summary", "payload": summary, "run_id": summary.get("run_id", "")})

    # -- dashboard fan-out --------------------------------------------
    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def _publish(self, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except (asyncio.QueueFull, RuntimeError):
                self._subscribers.discard(queue)

    # -- verification --------------------------------------------------
    def verify_chain(self, run_id: str) -> tuple[bool, str]:
        path = self._run_path(run_id)
        if not path.is_file():
            return False, f"no trace file for {run_id}"
        prev = "0" * 64
        expected_seq = 1
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                return False, f"line {number} is not valid JSON"
            stored_hash = record.pop("hash", None)
            stored_prev = record.pop("prev_hash", None)
            if record.get("seq") != expected_seq:
                return False, f"line {number} has seq {record.get('seq')}, expected {expected_seq}"
            if stored_prev != prev:
                return False, f"line {number} prev_hash mismatch"
            if compute_hash(stored_prev, record) != stored_hash:
                return False, f"line {number} hash mismatch (tampered)"
            prev = stored_hash
            expected_seq += 1
        return True, f"{expected_seq - 1} events verified"

    def verify_index_chain(self) -> tuple[bool, str]:
        path = self.index_path
        if not path.is_file():
            return True, "no index yet"
        prev = "0" * 64
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            record = json.loads(line)
            stored_hash = record.pop("hash", None)
            stored_prev = record.pop("prev_hash", None)
            if stored_prev != prev or compute_hash(stored_prev, record) != stored_hash:
                return False, f"index line {number} failed verification"
            prev = stored_hash
        return True, "index verified"

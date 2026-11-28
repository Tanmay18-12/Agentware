"""Kill switch with a file watcher, in-flight I/O registry, and halt report."""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from weakref import ReferenceType, WeakKeyDictionary, ref

logger = logging.getLogger(__name__)


class KilledError(RuntimeError):
    """Raised when work is attempted after the kill switch has been triggered."""


CancelFunction = Callable[[], Any | Awaitable[Any]]


class InFlight:
    """Thread-safe registry of active provider operations and their abort callbacks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._operations: dict[str, tuple[str, CancelFunction]] = {}

    def register(self, name: str, cancel_fn: CancelFunction) -> str:
        token = uuid.uuid4().hex
        with self._lock:
            self._operations[token] = (name, cancel_fn)
        return token

    def unregister(self, token: str) -> None:
        with self._lock:
            self._operations.pop(token, None)

    async def cancel_all(self) -> list[dict[str, str]]:
        with self._lock:
            operations = list(self._operations.items())
            self._operations.clear()
        cancelled: list[dict[str, str]] = []
        for token, (name, cancel_fn) in operations:
            try:
                result = cancel_fn()
                if inspect.isawaitable(result):
                    await result
            except Exception as error:
                detail = f"{type(error).__name__}: {error}"
                logger.error("in-flight cancellation failed", extra={"operation": name, "error": detail})
                cancelled.append({"name": name, "status": "failed", "error": detail})
            else:
                cancelled.append({"name": name, "status": "cancelled"})
            finally:
                self.unregister(token)
        return cancelled


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class KillSwitch:
    def __init__(self, path: Path, in_flight: InFlight | None = None):
        self.path = path
        self.in_flight = in_flight or InFlight()
        self._commit_locks: WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Lock
        ] = WeakKeyDictionary()
        self._commit_locks_lock = threading.Lock()
        self._event = threading.Event()
        self._lock = threading.RLock()
        self._file_stop = threading.Event()
        self._file_thread = threading.Thread(
            target=KillSwitch._watch_files,
            args=(ref(self),),
            name="meetingpilot-kill-file",
            daemon=True,
        )
        self.triggered_at: str | None = None
        self.triggered_by: str | None = None
        self.reason: str | None = None
        self.file_error: str | None = None
        self._trigger_monotonic: float | None = None
        self._halted_monotonic: float | None = None
        self._report: dict[str, Any] = {
            "time_to_halt_ms": None,
            "cancelled_in_flight_ops": [],
            "never_ran_queued_calls": [],
            "rolled_back_holds": [],
            "discarded_drafts": [],
            "cleanup_failures": [],
            "side_effects_after_kill": 0,
        }
        self._tasks_lock = threading.Lock()
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._file_thread.start()

    @property
    def sentinel_paths(self) -> tuple[Path, ...]:
        return (self.path, self.path.parent / "KILL")

    @property
    def commit_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._commit_locks_lock:
            lock = self._commit_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._commit_locks[loop] = lock
            return lock

    # -- state ---------------------------------------------------------
    def is_triggered(self) -> bool:
        with self._lock:
            if self._event.is_set():
                return True
            for sentinel in self.sentinel_paths:
                if sentinel.exists():
                    self._set("file", f"{sentinel.name} sentinel present")
                    return True
            return False

    def _set(self, by: str, reason: str) -> None:
        with self._lock:
            if self._event.is_set():
                return
            self.triggered_at = _now()
            self.triggered_by = by
            self.reason = reason
            self._trigger_monotonic = time.monotonic()
            self._event.set()

    @staticmethod
    def _watch_files(kill_ref: ReferenceType[KillSwitch]) -> None:
        while True:
            kill = kill_ref()
            if kill is None or kill._file_stop.wait(0.05):
                return
            for sentinel in kill.sentinel_paths:
                with kill._lock:
                    if sentinel.exists() and not kill._event.is_set():
                        kill._set("file", f"{sentinel.name} sentinel present")
            del kill

    def trigger(self, by: str = "operator", reason: str = "manual") -> dict[str, Any]:
        self._set(by, reason)
        self._write_sentinel(by, reason)
        return self.status()

    def _write_sentinel(self, by: str, reason: str) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(f"{self.triggered_at} {by} {reason}\n", encoding="utf-8")
        except OSError as error:
            self.file_error = f"{type(error).__name__}: {error}"
            logger.error("could not persist kill sentinel", extra={"path": str(self.path), "error": self.file_error})

    async def trigger_async(
        self, by: str = "operator", reason: str = "manual"
    ) -> dict[str, Any]:
        async with self.commit_lock:
            self._set(by, reason)
            self._write_sentinel(by, reason)
        await self.cancel_and_wait_tasks(except_task=asyncio.current_task())
        cancellations = await self.in_flight.cancel_all()
        self._record_cancellations(cancellations)
        self.complete_halt()
        return self.status()

    def reset(self, ack: bool = False) -> dict[str, Any]:
        if not ack:
            raise ValueError("resume requires explicit acknowledgement (resume --ack)")
        with self._lock:
            for sentinel in self.sentinel_paths:
                try:
                    sentinel.unlink()
                except FileNotFoundError:
                    continue
                except OSError as error:
                    logger.error(
                        "could not remove kill sentinel",
                        extra={
                            "path": str(sentinel),
                            "error": f"{type(error).__name__}: {error}",
                        },
                    )
            self.triggered_at = None
            self.triggered_by = None
            self.reason = None
            self.file_error = None
            self._trigger_monotonic = None
            self._halted_monotonic = None
            self._report = {
                "time_to_halt_ms": None,
                "cancelled_in_flight_ops": [],
                "never_ran_queued_calls": [],
                "rolled_back_holds": [],
                "discarded_drafts": [],
                "cleanup_failures": [],
                "side_effects_after_kill": 0,
            }
            self._event.clear()
        return self.status()

    def report(self) -> dict[str, Any]:
        with self._lock:
            report = dict(self._report)
            for key in (
                "cancelled_in_flight_ops",
                "never_ran_queued_calls",
                "rolled_back_holds",
                "discarded_drafts",
                "cleanup_failures",
            ):
                report[key] = list(report[key])
            return report

    def record_never_ran(self, tool: str, reason: str) -> None:
        with self._lock:
            item = {"tool": tool, "reason": reason}
            if item not in self._report["never_ran_queued_calls"]:
                self._report["never_ran_queued_calls"].append(item)

    def record_rolled_back_hold(self, event_id: str) -> None:
        with self._lock:
            if event_id not in self._report["rolled_back_holds"]:
                self._report["rolled_back_holds"].append(event_id)

    def record_discarded_draft(self, path: str) -> None:
        with self._lock:
            if path not in self._report["discarded_drafts"]:
                self._report["discarded_drafts"].append(path)

    def record_cleanup_failure(self, detail: str) -> None:
        with self._lock:
            if detail not in self._report["cleanup_failures"]:
                self._report["cleanup_failures"].append(detail)

    def record_side_effect_after_kill(self) -> None:
        with self._lock:
            self._report["side_effects_after_kill"] += 1

    def _record_cancellations(self, cancellations: list[dict[str, str]]) -> None:
        with self._lock:
            self._report["cancelled_in_flight_ops"].extend(cancellations)

    def complete_halt(self) -> None:
        with self._lock:
            if self._halted_monotonic is not None:
                return
            self._halted_monotonic = time.monotonic()
            if self._trigger_monotonic is not None:
                self._report["time_to_halt_ms"] = round(
                    (self._halted_monotonic - self._trigger_monotonic) * 1000, 2
                )

    def status(self) -> dict[str, Any]:
        triggered = self.is_triggered()
        return {
            "triggered": triggered,
            "state": "HALTED" if triggered else "RUNNING",
            "triggered_at": self.triggered_at,
            "triggered_by": self.triggered_by,
            "reason": self.reason,
            "file_error": self.file_error,
            "kill_report": self.report() if triggered else None,
        }

    def check(self) -> None:
        if self.is_triggered():
            raise KilledError(f"kill switch active ({self.reason or 'flag'})")

    def track_task(self, name: str, task: asyncio.Task[Any]) -> None:
        with self._tasks_lock:
            self._tasks[name] = task
        task.add_done_callback(lambda _task: self.untrack_task(name, task))

    def untrack_task(self, name: str, task: asyncio.Task[Any]) -> None:
        with self._tasks_lock:
            if self._tasks.get(name) is task:
                self._tasks.pop(name, None)

    def cancel_tasks(self, *, except_task: asyncio.Task[Any] | None = None) -> list[str]:
        with self._tasks_lock:
            tasks = list(self._tasks.items())
        cancelled: list[str] = []
        for name, task in tasks:
            if (
                task is not except_task
                and not task.done()
                and task.cancelling() == 0
            ):
                task.cancel()
                cancelled.append(name)
        return cancelled

    async def cancel_and_wait_tasks(
        self, *, except_task: asyncio.Task[Any] | None = None
    ) -> list[str]:
        with self._tasks_lock:
            tasks = list(self._tasks.items())
        cancelled: list[str] = []
        pending: list[asyncio.Task[Any]] = []
        for name, task in tasks:
            if task is except_task or task.done():
                continue
            if task.cancelling() == 0:
                task.cancel()
                cancelled.append(name)
            pending.append(task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return cancelled

    # -- async integration --------------------------------------------
    async def watch(self, *tasks: asyncio.Task[Any], poll_s: float = 0.05) -> None:
        """Cancel tasks and abort registered I/O as soon as either sentinel appears."""
        while not self.is_triggered():
            await asyncio.sleep(poll_s)
        await self.cancel_and_wait_tasks()
        for task in tasks:
            if not task.done() and task.cancelling() == 0:
                task.cancel()
        cancellations = await self.in_flight.cancel_all()
        self._record_cancellations(cancellations)
        await asyncio.gather(*tasks, return_exceptions=True)
        self.complete_halt()

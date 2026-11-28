"""Persisted owner digest, sender nudge, meeting reminder, and wrap-up jobs."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .event_bus import now_iso
from .policy_gateway import new_action

logger = logging.getLogger(__name__)


class JobScheduler:
    def __init__(self, services: Any):
        self.settings = services.settings
        self.bus = services.bus
        self.store = services.bus.store
        self.mail = services.mail
        self.calendar = services.calendar
        self.kill = services.kill
        self.orchestrator = services.orchestrator
        self.gateway = services.orchestrator.gateway
        self.runtime = services.orchestrator.runtime
        self.prefs = services.settings.prefs

    def ensure_daily_digest(self, now: datetime | None = None) -> str:
        now = _as_utc(now or datetime.now(timezone.utc))
        owner_tz = ZoneInfo(self.prefs.owner_tz)
        local_now = now.astimezone(owner_tz)
        digest_day = local_now.date()
        local_due = datetime.combine(digest_day, time(hour=17), tzinfo=owner_tz)
        due_at = max(local_now, local_due).astimezone(timezone.utc)
        job_id = f"daily-digest:{digest_day.isoformat()}"
        self.store.schedule_job(
            job_id,
            "daily_digest",
            due_at.isoformat(),
            {"local_date": digest_day.isoformat()},
        )
        return job_id

    async def run_due_jobs(
        self, now: datetime | None = None, *, schedule_digest: bool = True
    ) -> int:
        now = _as_utc(now or datetime.now(timezone.utc))
        if self.kill.is_triggered():
            return 0
        self.store.fail_interrupted_jobs(
            (now - timedelta(minutes=5)).isoformat()
        )
        if schedule_digest:
            self.ensure_daily_digest(now)
        jobs = self.store.list_due_jobs(now.isoformat(), limit=20)
        completed = 0
        for item in jobs:
            if self.kill.is_triggered():
                break
            job = self.store.claim_job(item["id"])
            if job is None:
                continue
            task = asyncio.create_task(self._run_job(job, now))
            task_name = f"scheduled-job:{job['id']}"
            self.kill.track_task(task_name, task)
            watcher = asyncio.create_task(self.kill.watch(task))
            try:
                await task
                completed += 1
            except asyncio.CancelledError:
                if not self.kill.is_triggered():
                    raise
                break
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                self.kill.untrack_task(task_name, task)
        return completed

    async def _run_job(self, job: dict[str, Any], now: datetime) -> None:
        run_id = f"run_job_{hashlib.sha256(job['id'].encode()).hexdigest()[:12]}"
        self.store.start_run(run_id, f"job:{job['id']}", now.isoformat())
        self.bus.emit(
            run_id,
            "scheduler",
            "job_started",
            {"job_id": job["id"], "kind": job["kind"], "attempt": job["attempts"]},
        )
        status = "done"
        error_text = None
        try:
            if job["kind"] == "daily_digest":
                await self._daily_digest(run_id, job)
            elif job["kind"] == "sender_nudge":
                await self._sender_nudge(run_id, job)
            elif job["kind"] == "meeting_reminder":
                await self._meeting_reminder(run_id, job, now)
            elif job["kind"] == "meeting_wrapup":
                await self._meeting_wrapup(run_id, job)
            else:
                status = "failed"
                error_text = f"unknown scheduled job kind: {job['kind']}"
        except asyncio.CancelledError:
            status = "cancelled"
            error_text = self.kill.reason or "scheduled job cancelled"
            self.store.finish_job(job["id"], status, error_text)
            self.bus.emit(
                run_id,
                "scheduler",
                "job_finished",
                {"job_id": job["id"], "kind": job["kind"], "status": status, "error": error_text},
            )
            self._record_job_run(run_id, job, status, error_text)
            raise
        except Exception as error:
            status = "failed"
            error_text = f"{type(error).__name__}: {error}"
            logger.exception(
                "scheduled job failed",
                extra={"run_id": run_id, "step_id": "scheduler", "job_id": job["id"]},
            )
        self.store.finish_job(job["id"], status, error_text)
        self.bus.emit(
            run_id,
            "scheduler",
            "job_finished",
            {"job_id": job["id"], "kind": job["kind"], "status": status, "error": error_text},
        )
        self._record_job_run(run_id, job, status, error_text)

    def _record_job_run(
        self, run_id: str, job: dict[str, Any], status: str, error_text: str | None
    ) -> None:
        summary = {
            "run_id": run_id,
            "message_id": f"job:{job['id']}",
            "outcome": (
                "SCHEDULED"
                if status == "done"
                else "HALTED"
                if status == "cancelled"
                else "FAILED"
            ),
            "decision": job["kind"],
            "human_interventions": 0,
            "minutes_saved": 0,
            "cost_usd": 0,
            "tool_calls": self.store.run_tool_calls(run_id),
            "errors": [error_text] if error_text else [],
        }
        self.store.finish_run(
            run_id,
            outcome=summary["outcome"],
            decision=summary["decision"],
            ended_at=now_iso(),
            tool_calls=summary["tool_calls"],
            cost_usd=0,
            human_interventions=0,
            minutes_saved=0,
            summary=summary,
        )
        self.bus.emit(run_id, "record", "run_summary", summary)
        self.bus.append_run_summary(summary)

    async def _sender_nudge(self, run_id: str, job: dict[str, Any]) -> None:
        payload = job["payload"]
        thread = self.store.get_thread_state(payload["thread_id"])
        if not thread or thread["status"] != "awaiting_sender":
            self.bus.emit(run_id, "scheduler", "job_skipped", {"reason": "thread no longer pending"})
            return
        result = await self._execute(
            run_id,
            job,
            "mail.send_scheduled",
            {
                "job_id": job["id"],
                "thread_id": payload["thread_id"],
                "to": payload["to"],
                "subject": f"Re: {_one_line(payload.get('subject') or 'meeting request')}",
                "body": (
                    "Just checking whether you would still like to continue this conversation. "
                    "No action is needed if your plans have changed."
                ),
                "in_reply_to": payload["message_id"],
            },
        )
        if result.allowed and result.executed:
            thread_payload = dict(thread["payload"])
            thread_payload["followup_nudged_at"] = now_iso()
            self.store.set_thread_state(
                payload["thread_id"], thread["run_id"], "closed", thread_payload
            )
        else:
            raise RuntimeError(f"sender nudge was not sent: {result.decision.explanation}")

    async def _meeting_reminder(
        self, run_id: str, job: dict[str, Any], now: datetime
    ) -> None:
        payload = job["payload"]
        thread = self.store.get_thread_state(payload["thread_id"])
        if not thread or thread["status"] != "confirmed":
            self.bus.emit(run_id, "scheduler", "job_skipped", {"reason": "meeting no longer booked"})
            return
        event_result = await self._execute(
            run_id,
            job,
            "calendar.get_own_event",
            {"event_id": payload["event_id"]},
        )
        if not event_result.allowed or not event_result.executed:
            raise RuntimeError(
                f"meeting lookup failed: {event_result.decision.explanation}"
            )
        event = event_result.result
        if not event or event.get("status") != "confirmed":
            self.bus.emit(run_id, "scheduler", "job_skipped", {"reason": "confirmed event not found"})
            return
        start = _as_utc(datetime.fromisoformat(event["start_utc"].replace("Z", "+00:00")))
        end = _as_utc(datetime.fromisoformat(event["end_utc"].replace("Z", "+00:00")))
        if end <= now:
            self.bus.emit(run_id, "scheduler", "job_skipped", {"reason": "meeting already ended"})
            return
        local_start = start.astimezone(ZoneInfo(self.prefs.owner_tz))
        result = await self._execute(
            run_id,
            job,
            "mail.send_scheduled",
            {
                "job_id": job["id"],
                "thread_id": payload["thread_id"],
                "to": payload["to"],
                "subject": f"Meeting reminder: {_one_line(event.get('title') or 'upcoming meeting')}",
                "body": (
                    f"Reminder: your meeting is scheduled for "
                    f"{local_start.strftime('%A, %B %d at %I:%M %p %Z')}."
                ),
                "in_reply_to": payload["message_id"],
            },
        )
        if not result.allowed or not result.executed:
            raise RuntimeError(f"meeting reminder was not sent: {result.decision.explanation}")

    async def _meeting_wrapup(self, run_id: str, job: dict[str, Any]) -> None:
        payload = job["payload"]
        event_result = await self._execute(
            run_id,
            job,
            "calendar.get_own_event",
            {"event_id": payload["event_id"]},
        )
        if not event_result.allowed or not event_result.executed:
            raise RuntimeError(
                f"meeting lookup failed: {event_result.decision.explanation}"
            )
        event = event_result.result
        if not event or event.get("status") != "confirmed":
            self.bus.emit(run_id, "scheduler", "job_skipped", {"reason": "confirmed meeting not found"})
            return
        result = await self._execute(
            run_id,
            job,
            "followup.file",
            {
                "thread_id": payload["thread_id"],
                "title": f"Meeting notes and actions: {payload['title']}",
                "due_date": _as_utc(
                    datetime.fromisoformat(payload["end_utc"].replace("Z", "+00:00"))
                )
                .astimezone(ZoneInfo(self.prefs.owner_tz))
                .date()
                .isoformat(),
                "note": "Capture meeting notes, decisions, and action items.",
            },
        )
        if not result.allowed or not result.executed:
            raise RuntimeError(f"meeting wrap-up was not filed: {result.decision.explanation}")

    async def _daily_digest(self, run_id: str, job: dict[str, Any]) -> None:
        digest_day = date.fromisoformat(job["payload"]["local_date"])
        owner_tz = ZoneInfo(self.prefs.owner_tz)
        day_start = datetime.combine(digest_day, time.min, tzinfo=owner_tz)
        day_end = day_start + timedelta(days=1)
        tomorrow_start = day_end.astimezone(timezone.utc)
        tomorrow_end = (day_end + timedelta(days=1)).astimezone(timezone.utc)
        events_result = await self._execute(
            run_id,
            job,
            "calendar.list_events",
            {
                "start_utc": tomorrow_start.isoformat(),
                "end_utc": tomorrow_end.isoformat(),
            },
        )
        if not events_result.allowed or not events_result.executed:
            raise RuntimeError(f"calendar read failed: {events_result.decision.explanation}")
        events = events_result.result or []
        triage = self.store.list_triage(
            day_start.astimezone(timezone.utc).isoformat(),
            day_end.astimezone(timezone.utc).isoformat(),
        )
        pending_threads = self.store.list_thread_states(("awaiting_sender",))
        open_items = self.store.list_deferred_items()
        quarantined = [row for row in triage if row["category"] == "suspicious"]
        tomorrow_rows = [
            event for event in events if event.get("status") not in {"cancelled", "deleted"}
        ]
        failed_jobs = self.store.list_scheduled_jobs(("failed",))
        body = _render_digest(
            digest_day,
            triage,
            pending_threads,
            open_items,
            quarantined,
            tomorrow_rows,
            failed_jobs,
            self.prefs.owner_tz,
        )
        result = await self._execute(
            run_id,
            job,
            "mail.send_digest",
            {
                "job_id": job["id"],
                "to": self.prefs.owner_email,
                "subject": f"MeetingPilot daily digest — {digest_day.isoformat()}",
                "body": body,
            },
        )
        if not result.allowed or not result.executed:
            raise RuntimeError(f"daily digest was not sent: {result.decision.explanation}")

    async def _execute(
        self, run_id: str, job: dict[str, Any], tool: str, args: dict[str, Any]
    ):
        action = new_action(run_id, "scheduler", tool, args, job["id"])
        return await self.gateway.execute(
            action,
            self.runtime,
            fresh=tool in {"calendar.get_own_event", "calendar.list_events"},
        )


def _render_digest(
    digest_day: date,
    triage: list[dict[str, Any]],
    pending_threads: list[dict[str, Any]],
    deferred_items: list[dict[str, Any]],
    quarantined: list[dict[str, Any]],
    tomorrow_events: list[dict[str, Any]],
    failed_jobs: list[dict[str, Any]],
    owner_tz: str,
) -> str:
    counts: dict[str, int] = {}
    for row in triage:
        counts[row["category"]] = counts.get(row["category"], 0) + 1
    lines = [
        f"MeetingPilot daily digest — {digest_day.isoformat()}",
        "",
        f"Handled: {len(triage)}",
        f"Pending sender responses: {len(pending_threads)}",
        f"Deferred: {sum(item['payload'].get('category') != 'suspicious' for item in deferred_items)}",
        f"Quarantined: {len(quarantined)}",
        "Triage: "
        + (", ".join(f"{key} {counts[key]}" for key in sorted(counts)) or "no messages"),
        "",
        "Tomorrow's schedule:",
    ]
    if tomorrow_events:
        for event in tomorrow_events[:20]:
            start = _as_utc(
                datetime.fromisoformat(str(event["start_utc"]).replace("Z", "+00:00"))
            )
            local = start.astimezone(ZoneInfo(owner_tz))
            lines.append(f"- {local.strftime('%H:%M %Z')} {str(event.get('title') or 'Meeting')[:100]}")
    else:
        lines.append("- No events scheduled.")
    lines.extend(["", "Things to know:"])
    owner_items = deferred_items
    if owner_items:
        for item in owner_items[:10]:
            payload = item["payload"]
            subject = _one_line(str(payload.get("subject") or "Untitled email"))
            reasons = "; ".join(payload.get("reasons", []))
            if payload.get("category") == "suspicious":
                reasons = "; ".join(filter(None, [reasons, "suspicious email quarantined"]))
            lines.append(f"- {subject[:140]}{': ' + reasons[:180] if reasons else ''}")
    else:
        lines.append("- Nothing requires owner attention.")
    recent_failures = failed_jobs[:5]
    if recent_failures:
        lines.extend(["", "Scheduled jobs needing attention:"])
        lines.extend(
            f"- {job['kind']}: {_one_line(job.get('last_error') or 'failed')[:180]}"
            for job in recent_failures
        )
    return "\n".join(lines)[:3800]


def _one_line(value: str) -> str:
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)

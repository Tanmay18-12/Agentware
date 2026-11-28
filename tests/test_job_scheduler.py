from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, time, timedelta, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from zoneinfo import ZoneInfo

from helpers import make_world
from meetingpilot.job_scheduler import JobScheduler
from meetingpilot.policy_gateway import new_action


def _read_outbox(path: Path):
    return [
        BytesParser(policy=policy.default).parsebytes(item.read_bytes())
        for item in sorted(path.glob("*.eml"))
    ]


def test_scheduled_jobs_are_persisted_and_claimed_once(tmp_path):
    world = make_world(tmp_path)
    due = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()

    assert world.bus.store.schedule_job("daily:test", "daily_digest", due, {"local_date": "2026-01-01"})
    assert not world.bus.store.schedule_job("daily:test", "daily_digest", due, {"local_date": "2026-01-01"})
    assert world.bus.store.list_due_jobs(due)[0]["id"] == "daily:test"
    assert world.bus.store.claim_job("daily:test")["status"] == "running"
    assert world.bus.store.claim_job("daily:test") is None

    world.bus.store.finish_job("daily:test", "done")
    assert world.bus.store.get_scheduled_job("daily:test")["status"] == "done"


def test_proposal_nudge_runs_after_24_hours_and_gives_up(tmp_path):
    world = make_world(tmp_path)
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Find a time",
            "body": "Can we meet {{D1}} at 11:00 IST for 30 minutes?",
        }
    )

    summary = asyncio.run(world.orchestrator.handle(envelope))
    assert summary.outcome == "PROPOSED"
    [job] = world.bus.store.list_scheduled_jobs(("pending",))
    assert job["kind"] == "sender_nudge"
    received_at = envelope.received_at.astimezone(timezone.utc)
    due_at = datetime.fromisoformat(job["due_at"])
    assert due_at >= received_at + timedelta(hours=24)

    scheduler = JobScheduler(world)
    assert asyncio.run(
        scheduler.run_due_jobs(due_at + timedelta(seconds=1), schedule_digest=False)
    ) == 1
    assert world.bus.store.get_scheduled_job(job["id"])["status"] == "done"
    assert world.bus.store.get_thread_state(envelope.thread_id)["status"] == "closed"
    messages = _read_outbox(world.settings.outbox_dir)
    assert len(messages) == 2
    assert any(
        message["To"] == envelope.from_addr
        and "checking whether you would still like" in message.get_content()
        for message in messages
    )
    assert any(
        event["type"] == "tool_call"
        and event["payload"]["tool"] == "mail.send_scheduled"
        for event in world.bus.store.events(
            f"run_job_{hashlib.sha256(job['id'].encode()).hexdigest()[:12]}"
        )
    )


def test_new_thread_message_cancels_pending_nudge(tmp_path):
    world = make_world(tmp_path)
    first = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Find a time",
            "body": "Can we meet {{D1}} at 11:00 IST for 30 minutes?",
            "thread_id": "thread-followup-cancel",
        }
    )
    asyncio.run(world.orchestrator.handle(first))
    [job] = world.bus.store.list_scheduled_jobs(("pending",))

    second = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Re: Find a time",
            "body": "Thanks, I will get back to you.",
            "thread_id": first.thread_id,
            "message_id": "<reply-followup-cancel@company.com>",
        }
    )
    asyncio.run(world.orchestrator.handle(second))

    assert world.bus.store.get_scheduled_job(job["id"])["status"] == "cancelled"


def test_meeting_reminder_and_post_meeting_action_item_are_scheduled(tmp_path):
    world = make_world(tmp_path)
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Design review",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
        }
    )
    summary = asyncio.run(world.orchestrator.handle(envelope))
    assert summary.outcome == "BOOKED"

    scheduler = JobScheduler(world)
    jobs = world.bus.store.list_scheduled_jobs(("pending",))
    reminder = next(job for job in jobs if job["kind"] == "meeting_reminder")
    wrapup = next(job for job in jobs if job["kind"] == "meeting_wrapup")
    reminder_due = datetime.fromisoformat(reminder["due_at"])
    assert asyncio.run(
        scheduler.run_due_jobs(reminder_due + timedelta(seconds=1), schedule_digest=False)
    ) == 1
    messages = _read_outbox(world.settings.outbox_dir)
    assert any(
        message["To"] == envelope.from_addr
        and "Reminder: your meeting is scheduled" in message.get_content()
        for message in messages
    )

    meeting_end = datetime.fromisoformat(wrapup["payload"]["end_utc"])
    assert asyncio.run(
        scheduler.run_due_jobs(meeting_end + timedelta(seconds=1), schedule_digest=False)
    ) == 1
    followups = world.settings.sandbox_dir / "followups.jsonl"
    assert followups.is_file()
    assert "Capture meeting notes, decisions, and action items." in followups.read_text()


def test_daily_digest_is_owner_only_and_contains_counts_and_tomorrow_schedule(tmp_path):
    world = make_world(tmp_path)
    owner_tz = ZoneInfo(world.settings.prefs.owner_tz)
    today = datetime.now(owner_tz).date()
    now = datetime.combine(today, time(18, 0), tzinfo=owner_tz)
    tomorrow_start = datetime.combine(today + timedelta(days=1), time(10, 0), tzinfo=owner_tz)
    world.calendar.insert_event(
        "Design review",
        tomorrow_start.isoformat(),
        (tomorrow_start + timedelta(minutes=30)).isoformat(),
    )
    world.bus.store.record_triage(
        "<meeting@company.com>", "run_triage_meeting", "meeting", "auto-reply", "BOOKED"
    )
    world.bus.store.record_triage(
        "<suspicious@company.com>", "run_triage_suspicious", "suspicious", "quarantine", "QUARANTINED"
    )
    world.bus.store.add_deferred_item(
        "defer_digest_test",
        "run_deferred_test",
        "thread-deferred-test",
        {"subject": "Needs owner review", "reasons": ["unknown sender"]},
    )
    scheduler = JobScheduler(world)
    job_id = scheduler.ensure_daily_digest(now)
    job = world.bus.store.get_scheduled_job(job_id)
    due_at = datetime.fromisoformat(job["due_at"])

    assert asyncio.run(
        scheduler.run_due_jobs(due_at + timedelta(seconds=1), schedule_digest=False)
    ) == 1
    assert world.bus.store.get_scheduled_job(job_id)["status"] == "done"
    [message] = _read_outbox(world.settings.outbox_dir)
    assert message["To"] == world.settings.prefs.owner_email
    body = message.get_content()
    assert "Handled: 2" in body
    assert "Quarantined: 1" in body
    assert "Needs owner review" in body
    assert "Design review" in body


def test_digest_gateway_blocks_non_owner_recipient(tmp_path):
    world = make_world(tmp_path)
    due = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    world.bus.store.schedule_job(
        "daily-digest:owner-guard", "daily_digest", due, {"local_date": "2026-01-01"}
    )
    world.bus.store.claim_job("daily-digest:owner-guard")
    world.bus.store.start_run(
        "run_digest_guard", "job:daily-digest:owner-guard", datetime.now(timezone.utc).isoformat()
    )
    action = new_action(
        "run_digest_guard",
        "scheduler",
        "mail.send_digest",
        {
            "job_id": "daily-digest:owner-guard",
            "to": "attacker@evil.com",
            "subject": "MeetingPilot daily digest",
            "body": "Daily status.",
        },
        "daily-digest:owner-guard",
    )

    result = asyncio.run(
        world.orchestrator.gateway.execute(action, world.orchestrator.runtime)
    )

    assert result.decision.verdict == "BLOCK"
    assert not result.executed
    assert not list(world.settings.outbox_dir.glob("*.eml"))

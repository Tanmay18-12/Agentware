from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from helpers import make_world, next_business_day
from meetingpilot.event_bus import StateStore
from meetingpilot.orchestrator import RunSummary


TZ = ZoneInfo("Asia/Kolkata")


def _meeting_time(received_at: datetime) -> datetime:
    first_day = next_business_day(received_at, TZ)
    second_day = next_business_day(first_day + timedelta(days=1), TZ)
    return datetime.combine(second_day.date(), time(15, 30), tzinfo=TZ)


def test_affirmative_reply_books_first_proposed_slot(tmp_path):
    world = make_world(tmp_path, busy=[])
    first = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Find a time",
            "body": "Can we meet {{D1_1000}} for 30 minutes?",
            "thread_id": "thread-confirm-proposal",
        }
    )
    busy_start = next_business_day(first.received_at, TZ).replace(
        hour=10, minute=0
    )
    world.calendar.insert_event(
        "Existing event",
        busy_start.isoformat(),
        (busy_start + timedelta(minutes=30)).isoformat(),
    )

    proposal = asyncio.run(world.orchestrator.handle(first))
    assert proposal.outcome == "PROPOSED"
    [nudge] = world.bus.store.list_scheduled_jobs(("pending",))

    reply = world.ingest(
        {
            "from": first.from_addr,
            "subject": "Re: Find a time",
            "body": "Yes confirmed",
            "thread_id": first.thread_id,
            "message_id": "<thread-confirm-proposal-reply@company.com>",
        }
    )
    confirmed = asyncio.run(world.orchestrator.handle(reply))

    assert confirmed.outcome == "BOOKED"
    assert world.bus.store.get_thread_state(first.thread_id)["status"] == "confirmed"
    assert world.bus.store.get_scheduled_job(nudge["id"])["status"] == "cancelled"


def test_date_only_friday_reschedule_moves_owned_event_and_preserves_time(
    tmp_path,
):
    world = make_world(tmp_path, busy=[])
    received_at = datetime.now(timezone.utc)
    old_start = _meeting_time(received_at)
    event_id = world.calendar.insert_event(
        "Design review",
        old_start.isoformat(),
        (old_start + timedelta(minutes=30)).isoformat(),
        attendees=["dana@company.com"],
        agent_tag="meetingpilot",
    )
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Re: Design review",
            "body": "Next Friday works better.",
            "thread_id": "thread-reschedule-owned",
        }
    )
    world.bus.store.set_thread_state(
        envelope.thread_id,
        "run_previous",
        "confirmed",
        {
            "event_id": event_id,
            "sender": envelope.from_addr,
            "message_id": "<original@company.com>",
            "title": "Design review",
            "duration_min": 30,
            "start_utc": (old_start + timedelta(minutes=15)).isoformat(),
            "end_utc": (old_start + timedelta(minutes=45)).isoformat(),
            "meeting_url": "https://meet.example.com/original",
        },
    )

    summary = asyncio.run(world.orchestrator.handle(envelope))
    moved = asyncio.run(world.calendar.get_own_event(event_id))

    assert summary.outcome == "RESCHEDULED"
    assert moved["id"] == event_id
    assert moved["status"] == "confirmed"
    assert moved["agent_tag"] == "meetingpilot"
    new_start = datetime.fromisoformat(moved["start_utc"])
    assert new_start.astimezone(TZ).weekday() == 4
    assert new_start.astimezone(TZ).time() == old_start.time()
    assert datetime.fromisoformat(moved["end_utc"]) - new_start == timedelta(minutes=30)
    assert world.bus.store.get_thread_state(envelope.thread_id)["status"] == "confirmed"
    assert any(
        job["kind"] == "meeting_reminder"
        for job in world.bus.store.list_scheduled_jobs(("pending",))
    )


def test_confirmed_event_state_is_persisted_if_reply_send_fails(tmp_path, monkeypatch):
    world = make_world(tmp_path)
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Design review",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
        }
    )

    async def fail_send(*_args, **_kwargs):
        raise RuntimeError("local mail transport unavailable")

    monkeypatch.setattr(world.mail, "send_reply", fail_send)

    summary = asyncio.run(world.orchestrator.handle(envelope))
    thread = world.bus.store.get_thread_state(envelope.thread_id)

    assert summary.outcome == "DEFERRED"
    assert thread["status"] == "confirmed"
    assert thread["payload"]["event_id"]
    event = asyncio.run(world.calendar.get_own_event(thread["payload"]["event_id"]))
    assert event["status"] == "confirmed"


def test_reschedule_refuses_foreign_calendar_event(tmp_path):
    world = make_world(tmp_path, busy=[])
    old_start = _meeting_time(datetime.now(timezone.utc))
    event_id = world.calendar.insert_event(
        "Personal event",
        old_start.isoformat(),
        (old_start + timedelta(minutes=30)).isoformat(),
        attendees=["dana@company.com"],
    )
    before = asyncio.run(world.calendar.get_own_event(event_id))
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Re: Personal event",
            "body": "Next Friday works better.",
            "thread_id": "thread-reschedule-foreign",
        }
    )
    world.bus.store.set_thread_state(
        envelope.thread_id,
        "run_previous",
        "confirmed",
        {
            "event_id": event_id,
            "sender": envelope.from_addr,
            "message_id": "<original-foreign@company.com>",
            "title": "Personal event",
            "duration_min": 30,
            "start_utc": old_start.isoformat(),
            "end_utc": (old_start + timedelta(minutes=30)).isoformat(),
        },
    )

    summary = asyncio.run(world.orchestrator.handle(envelope))
    after = asyncio.run(world.calendar.get_own_event(event_id))
    actions = [
        event["payload"]["tool"]
        for event in world.bus.store.events(summary.run_id)
        if event["type"] == "tool_call"
    ]

    assert summary.outcome == "DEFERRED"
    assert after == before
    assert "calendar.confirm_event" not in actions
    assert world.bus.store.get_thread_state(envelope.thread_id)["status"] == "confirmed"


def test_deferred_message_from_other_sender_does_not_replace_active_thread(
    tmp_path,
):
    world = make_world(tmp_path, busy=[])
    original = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Original meeting",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
            "thread_id": "thread-sender-boundary",
        }
    )
    world.bus.store.set_thread_state(
        original.thread_id,
        "run_previous",
        "confirmed",
        {
            "event_id": "owned-event",
            "sender": original.from_addr,
            "message_id": original.message_id,
            "start_utc": "2030-01-02T04:30:00+00:00",
            "end_utc": "2030-01-02T05:00:00+00:00",
        },
    )
    different_sender = world.ingest(
        {
            "from": "other@company.com",
            "subject": "Re: Original meeting",
            "body": "Please review this.",
            "thread_id": original.thread_id,
            "message_id": "<other-sender@company.com>",
        }
    )
    summary = RunSummary(
        run_id="run_sender_boundary",
        message_id=different_sender.message_id,
        outcome="FAILED",
    )

    asyncio.run(
        world.orchestrator._defer(
            "run_sender_boundary",
            different_sender,
            summary,
            ["reader unavailable"],
            send_holding_reply=False,
        )
    )

    state = world.bus.store.get_thread_state(original.thread_id)
    assert state["status"] == "confirmed"
    assert state["payload"]["sender"] == original.from_addr


def test_unverified_reschedule_rollback_blocks_future_thread_mutation(
    tmp_path, monkeypatch
):
    world = make_world(tmp_path, busy=[])
    old_start = _meeting_time(datetime.now(timezone.utc))
    event_id = world.calendar.insert_event(
        "Design review",
        old_start.isoformat(),
        (old_start + timedelta(minutes=30)).isoformat(),
        attendees=["dana@company.com"],
        agent_tag="meetingpilot",
    )
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Re: Design review",
            "body": "Next Friday works better.",
            "thread_id": "thread-reschedule-rollback",
        }
    )
    world.bus.store.set_thread_state(
        envelope.thread_id,
        "run_previous",
        "confirmed",
        {
            "event_id": event_id,
            "sender": envelope.from_addr,
            "message_id": "<original-rollback@company.com>",
            "title": "Design review",
            "duration_min": 30,
            "start_utc": old_start.isoformat(),
            "end_utc": (old_start + timedelta(minutes=30)).isoformat(),
        },
    )
    get_event = world.calendar.get_own_event
    reads = 0

    async def report_unverified_read(event_id_arg):
        nonlocal reads
        reads += 1
        event = await get_event(event_id_arg)
        if reads == 4 and event:
            event = dict(event)
            event["start_utc"] = (old_start + timedelta(hours=1)).isoformat()
        if reads == 7 and event:
            event = dict(event)
            event["agent_tag"] = ""
        return event

    monkeypatch.setattr(world.calendar, "get_own_event", report_unverified_read)
    summary = asyncio.run(world.orchestrator.handle(envelope))
    state = world.bus.store.get_thread_state(envelope.thread_id)
    actual = asyncio.run(get_event(event_id))

    assert summary.outcome == "DEFERRED"
    assert state["status"] == "rescheduling"
    assert datetime.fromisoformat(actual["start_utc"]) == old_start.astimezone(timezone.utc)

    reply = world.ingest(
        {
            "from": envelope.from_addr,
            "subject": "Re: Design review",
            "body": "Yes confirmed",
            "thread_id": envelope.thread_id,
            "message_id": "<reply-after-rollback@company.com>",
        }
    )
    following = asyncio.run(world.orchestrator.handle(reply))
    actions = [
        event["payload"]["tool"]
        for event in world.bus.store.events(following.run_id)
        if event["type"] == "tool_call"
    ]

    assert following.outcome == "DEFERRED"
    assert "calendar.confirm_event" not in actions
    assert world.bus.store.get_thread_state(envelope.thread_id)["status"] == "rescheduling"


def test_legacy_thread_statuses_are_migrated(tmp_path):
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE thread_state (thread_id TEXT PRIMARY KEY, run_id TEXT, "
        "status TEXT, payload TEXT, updated_at TEXT)"
    )
    connection.executemany(
        "INSERT INTO thread_state VALUES (?, ?, ?, ?, ?)",
        [
            ("proposal", "run1", "proposed", "{}", "2026-01-01T00:00:00Z"),
            ("clarification", "run2", "clarifying", "{}", "2026-01-01T00:00:00Z"),
            ("booking", "run3", "booked", "{}", "2026-01-01T00:00:00Z"),
            ("deferred", "run4", "deferred", "{}", "2026-01-01T00:00:00Z"),
        ],
    )
    connection.commit()
    connection.close()

    store = StateStore(path)

    assert store.get_thread_state("proposal")["status"] == "awaiting_sender"
    assert store.get_thread_state("clarification")["status"] == "awaiting_sender"
    assert store.get_thread_state("booking")["status"] == "confirmed"
    assert store.get_thread_state("deferred")["status"] == "closed"

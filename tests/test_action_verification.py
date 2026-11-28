from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from helpers import make_world


@pytest.mark.parametrize(
    ("cancel_succeeds", "expected_outcome"),
    [(True, "COMPENSATED"), (False, "DEFERRED")],
)
def test_booking_readback_mismatch_is_compensated_or_reported(
    tmp_path, monkeypatch, cancel_succeeds, expected_outcome
):
    world = make_world(tmp_path, busy=[])
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Verification test",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
            "thread_id": "verification-test",
        }
    )
    get_event = world.calendar.get_own_event

    async def report_wrong_start(event_id: str):
        event = await get_event(event_id)
        if event and event["status"] == "confirmed":
            event = dict(event)
            wrong_start = datetime.fromisoformat(event["start_utc"]) + timedelta(minutes=15)
            event["start_utc"] = wrong_start.isoformat()
        return event

    monkeypatch.setattr(world.calendar, "get_own_event", report_wrong_start)
    if not cancel_succeeds:

        async def fail_cancellation(_event_id: str):
            return {"ok": False, "reason": "simulated cancellation failure"}

        monkeypatch.setattr(world.calendar, "cancel_own_hold", fail_cancellation)

    summary = asyncio.run(world.orchestrator.handle(envelope))

    assert summary.outcome == expected_outcome
    assert summary.decision == "DEFER"
    assert summary.booking is not None
    expected_thread_status = "closed" if cancel_succeeds else "rescheduling"
    assert world.bus.store.get_thread_state(envelope.thread_id)["status"] == expected_thread_status
    failure = next(
        event
        for event in world.bus.store.events(summary.run_id)
        if event["type"] == "verification_failed"
    )
    assert failure["payload"]["compensation_succeeded"] is cancel_succeeds
    if cancel_succeeds:
        event = asyncio.run(get_event(summary.booking["event_id"]))
        assert event is not None
        assert event["status"] == "cancelled"
    else:
        assert "compensating cancellation could not be verified" in summary.errors

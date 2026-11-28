from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from helpers import base_prefs, make_world
from meetingpilot.kill_switch import KilledError
from meetingpilot.planner import BoundedPlanner
from meetingpilot.schemas import Decision, MeetingIntent, SlotCandidate, TimeWindow


def _intent() -> MeetingIntent:
    return MeetingIntent(
        kind="meeting_request",
        confidence=0.95,
        title="Planning session",
        duration_min=30,
        windows=[TimeWindow(raw_phrase="tomorrow", tz="UTC")],
        attendees=["dana@company.com"],
    )


def _slot(start: datetime | None = None) -> SlotCandidate:
    start = start or datetime.now(timezone.utc) + timedelta(days=2)
    return SlotCandidate(start_utc=start, end_utc=start + timedelta(minutes=30))


def _planner(world, transport):
    world.settings.planner_mode = "anthropic"
    world.settings.anthropic_api_key = "local-test-key"
    world.settings.anthropic_base_url = "https://planner.invalid/v1"
    planner = BoundedPlanner(
        world.settings,
        world.orchestrator.gateway,
        world.orchestrator.runtime,
        world.kill,
        transport,
    )
    return planner


def _reserve_test_cost(_amount: float) -> None:
    pass


def test_planner_tool_result_flows_through_gateway_and_can_only_downgrade(tmp_path):
    world = make_world(tmp_path)
    envelope = world.ingest(
        {"from": "dana@company.com", "subject": "Planning", "body": "Meet tomorrow."}
    )
    slot = _slot()
    query = {
        "start_utc": slot.start_utc.isoformat(),
        "end_utc": slot.end_utc.isoformat(),
    }
    requests = []

    async def handle_request(request):
        body = json.loads(request.content)
        requests.append((request, body))
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "busy-check-1",
                            "name": "calendar.freebusy",
                            "input": query,
                        }
                    ],
                    "stop_reason": "tool_use",
                },
            )
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": '{"action":"PROPOSE"}'}],
                "stop_reason": "end_turn",
            },
        )

    planner = _planner(world, httpx.MockTransport(handle_request))
    result = asyncio.run(
        planner.refine(
            "run_planner_test",
            envelope,
            _intent(),
            Decision(kind="BOOK", slots=[slot]),
            reserve_cost=_reserve_test_cost,
        )
    )

    assert result.decision is not None
    assert result.decision.kind == "PROPOSE"
    assert len(requests) == 2
    assert requests[0][0].headers["x-api-key"] == "local-test-key"
    assert requests[0][1]["tool_choice"] == {
        "type": "tool",
        "name": "calendar.freebusy",
    }
    events = world.bus.store.events("run_planner_test")
    assert any(
        event["type"] == "tool_call"
        and event["payload"]["tool"] == "calendar.freebusy"
        and event["step_id"] == "plan"
        for event in events
    )


def test_planner_rejects_tool_call_outside_the_candidate_interval(tmp_path):
    world = make_world(tmp_path)
    envelope = world.ingest(
        {"from": "dana@company.com", "subject": "Planning", "body": "Meet tomorrow."}
    )
    slot = _slot()

    async def handle_request(_request):
        return httpx.Response(
            200,
            json={
                "content": [
                    {
                        "type": "tool_use",
                        "id": "busy-check-2",
                        "name": "calendar.freebusy",
                        "input": {
                            "start_utc": "2030-01-01T00:00:00+00:00",
                            "end_utc": "2030-01-02T00:00:00+00:00",
                        },
                    }
                ],
                "stop_reason": "tool_use",
            },
        )

    planner = _planner(world, httpx.MockTransport(handle_request))
    result = asyncio.run(
        planner.refine(
            "run_planner_bounds",
            envelope,
            _intent(),
            Decision(kind="BOOK", slots=[slot]),
            reserve_cost=_reserve_test_cost,
        )
    )

    assert result.decision is None
    assert result.fallback_reason == "tool_call_outside_bounds"
    assert world.bus.store.events("run_planner_bounds") == []


def test_planner_fails_closed_if_a_freshly_checked_slot_is_busy(tmp_path):
    world = make_world(tmp_path, busy=[])
    envelope = world.ingest(
        {"from": "dana@company.com", "subject": "Planning", "body": "Meet tomorrow."}
    )
    slot = _slot()
    world.calendar.insert_event(
        "Busy", slot.start_utc.isoformat(), slot.end_utc.isoformat()
    )
    query = {
        "start_utc": slot.start_utc.isoformat(),
        "end_utc": slot.end_utc.isoformat(),
    }
    requests = 0

    async def handle_request(_request):
        nonlocal requests
        requests += 1
        if requests == 1:
            return httpx.Response(
                200,
                json={
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "busy-check-3",
                            "name": "calendar.freebusy",
                            "input": query,
                        }
                    ],
                    "stop_reason": "tool_use",
                },
            )
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": '{"action":"BOOK"}'}],
                "stop_reason": "end_turn",
            },
        )

    planner = _planner(world, httpx.MockTransport(handle_request))
    result = asyncio.run(
        planner.refine(
            "run_planner_busy",
            envelope,
            _intent(),
            Decision(kind="BOOK", slots=[slot]),
            reserve_cost=_reserve_test_cost,
        )
    )

    assert result.decision is not None
    assert result.decision.kind == "DEFER"
    assert result.decision.reasons == ["planner availability check found no free slot"]


def test_planner_respects_run_cost_budget_before_request(tmp_path):
    world = make_world(
        tmp_path,
        prefs=base_prefs(cost_per_run_usd=0.005),
    )
    envelope = world.ingest(
        {"from": "dana@company.com", "subject": "Planning", "body": "Meet tomorrow."}
    )
    slot = _slot()

    async def unexpected_request(_request):
        raise AssertionError("planner must not call Anthropic over the configured budget")

    planner = _planner(world, httpx.MockTransport(unexpected_request))
    result = asyncio.run(
        planner.refine(
            "run_planner_budget",
            envelope,
            _intent(),
            Decision(kind="BOOK", slots=[slot]),
            reserve_cost=_reserve_test_cost,
        )
    )

    assert result.decision is None
    assert result.fallback_reason == "planner_cost_budget"
    assert result.reserved_cost_usd == 0


def test_planner_checks_kill_before_external_request(tmp_path):
    world = make_world(tmp_path)
    envelope = world.ingest(
        {"from": "dana@company.com", "subject": "Planning", "body": "Meet tomorrow."}
    )
    world.kill.trigger(by="test", reason="planner kill test")

    async def unexpected_request(_request):
        raise AssertionError("planner must not call Anthropic after the kill")

    planner = _planner(world, httpx.MockTransport(unexpected_request))
    reserved = []
    with pytest.raises(KilledError):
        asyncio.run(
            planner.refine(
                "run_planner_killed",
                envelope,
                _intent(),
                Decision(kind="BOOK", slots=[_slot()]),
                reserve_cost=reserved.append,
            )
        )
    assert reserved == []


def test_orchestrator_falls_back_to_fixed_decision_without_planner_credentials(tmp_path):
    world = make_world(tmp_path)
    world.settings.planner_mode = "anthropic"
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Planning",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
        }
    )

    summary = asyncio.run(world.orchestrator.handle(envelope))

    assert summary.decision == "BOOK"
    assert any(
        event["type"] == "planner_fallback"
        and event["payload"]["reason"] == "missing_api_key"
        for event in world.bus.store.events(summary.run_id)
    )


def test_orchestrator_records_planner_decision_and_cost_reserve(tmp_path):
    world = make_world(tmp_path)
    world.settings.planner_mode = "anthropic"
    world.settings.anthropic_api_key = "local-test-key"
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Planning",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
        }
    )

    async def handle_request(request):
        body = json.loads(request.content)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        assert world.orchestrator.store.total(f"cost:{today}") >= 0.01
        if body["tool_choice"]["type"] == "tool":
            user_content = json.loads(body["messages"][0]["content"])
            slot = user_content["candidate_slots_utc"][0]
            return httpx.Response(
                200,
                json={
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "orchestrator-check",
                            "name": "calendar.freebusy",
                            "input": slot,
                        }
                    ],
                    "stop_reason": "tool_use",
                },
            )
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": '{"action":"DEFER"}'}],
                "stop_reason": "end_turn",
            },
        )

    world.orchestrator.planner = BoundedPlanner(
        world.settings,
        world.orchestrator.gateway,
        world.orchestrator.runtime,
        world.kill,
        httpx.MockTransport(handle_request),
    )
    summary = asyncio.run(world.orchestrator.handle(envelope))

    assert summary.decision == "DEFER"
    assert summary.cost_usd >= 0.01
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert world.orchestrator.store.total(f"cost:{today}") >= 0.01
    events = world.bus.store.events(summary.run_id)
    assert any(
        event["type"] == "planner_decision"
        and event["payload"]["kind"] == "DEFER"
        for event in events
    )

"""Safe autonomous alternatives replace human approval steps."""

from __future__ import annotations

import asyncio

from helpers import base_prefs, make_world


def _run_vip_request(tmp_path):
    world = make_world(tmp_path, prefs=base_prefs(min_notice_hours=0), busy=[])
    envelope = world.ingest(
        {
            "from": "ceo@company.com",
            "subject": "Board sync",
            "body": "Can we meet {{D1_1000}} for 30 minutes?",
        }
    )
    summary = asyncio.run(world.orchestrator.handle(envelope))
    return world, summary


def test_high_risk_request_is_deferred_without_human_approval_trace(tmp_path):
    world, summary = _run_vip_request(tmp_path)

    assert summary.decision == "DEFER"
    assert summary.outcome == "DEFERRED"
    [item] = world.bus.store.list_deferred_items()
    assert item["payload"]["reasons"] == ["vip_sender"]
    assert item["payload"]["holding_reply_sent"] is True
    assert list(world.settings.outbox_dir.glob("*.eml"))

    events = world.bus.store.events(summary.run_id)
    event_types = [event["type"] for event in events]
    assert "deferred_item_added" in event_types
    assert not any("approv" in event_type for event_type in event_types)
    assert all(event.get("payload", {}).get("human_interventions") != 1 for event in events)


def test_deferred_items_are_informational_and_resolve_once(tmp_path):
    world, _summary = _run_vip_request(tmp_path)
    [item] = world.bus.store.list_deferred_items()

    assert world.bus.store.resolve_deferred_item(item["id"]) is True
    assert world.bus.store.resolve_deferred_item(item["id"]) is False
    assert world.bus.store.list_deferred_items() == []
    assert world.bus.store.list_deferred_items("resolved")[0]["id"] == item["id"]


def test_fresh_state_store_has_no_approval_queue_table(tmp_path):
    world, _summary = _run_vip_request(tmp_path)

    tables = {
        row["name"]
        for row in world.bus.store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "approvals" not in tables
    assert "deferred_items" in tables


def test_unexpected_failure_is_recorded_for_owner_attention(tmp_path, monkeypatch):
    world = make_world(tmp_path)
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Unexpected reader failure",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
        }
    )

    async def fail_reader(_envelope):
        raise RuntimeError("unexpected reader failure")

    monkeypatch.setattr(world.orchestrator.reader, "read", fail_reader)
    summary = asyncio.run(world.orchestrator.handle(envelope))

    assert summary.outcome == "DEFERRED"
    assert summary.decision == "DEFER"
    assert "RuntimeError: unexpected reader failure" in summary.errors
    [item] = world.bus.store.list_deferred_items()
    assert item["payload"]["holding_reply_sent"] is False
    assert item["payload"]["draft_created"] is False
    events = world.bus.store.events(summary.run_id)
    assert any(
        event["type"] == "decision" and event["payload"]["kind"] == "DEFER"
        for event in events
    )

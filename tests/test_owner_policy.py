from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from helpers import make_world
from meetingpilot.config import OwnerPolicy, Settings, load_owner_policy
from meetingpilot.policy_gateway import new_action


def test_owner_policy_loads_and_normalizes_domains(tmp_path):
    path = tmp_path / "owner_policy.yaml"
    path.write_text(
        "version: 1\nauto_book_domains: [Company.COM]\n"
        "always_defer_senders: [CEO@Company.COM]\n",
        encoding="utf-8",
    )

    policy = load_owner_policy(path)

    assert policy.auto_book_domains == ("company.com",)
    assert policy.always_defer_senders == ("ceo@company.com",)


@pytest.mark.parametrize(
    "content",
    [
        "version: 1\nunexpected: true\n",
        "version: 2\n",
        "max_attendees: 0\n",
        "auto_book_domains: [\"*.company.com\"]\n",
        "always_defer_senders: [\"not-an-email\"]\n",
    ],
)
def test_owner_policy_rejects_unknown_or_invalid_values(tmp_path, content):
    path = tmp_path / "owner_policy.yaml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ValidationError):
        load_owner_policy(path)


def test_settings_loads_owner_policy_from_configured_path(tmp_path, monkeypatch):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text("auto_booking_enabled: false\n", encoding="utf-8")
    monkeypatch.setenv("OWNER_POLICY_PATH", str(policy_path))

    settings = Settings.from_env(root=tmp_path)

    assert settings.owner_policy_path == policy_path
    assert settings.owner_policy.auto_booking_enabled is False


def test_settings_fails_startup_for_invalid_owner_policy(tmp_path, monkeypatch):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text("unknown_key: true\n", encoding="utf-8")
    monkeypatch.setenv("OWNER_POLICY_PATH", str(policy_path))

    with pytest.raises(ValidationError):
        Settings.from_env(root=tmp_path)


def test_settings_fails_startup_when_owner_policy_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_POLICY_PATH", str(tmp_path / "missing.yaml"))

    with pytest.raises(FileNotFoundError, match="owner policy file not found"):
        Settings.from_env(root=tmp_path)


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("PLANNER_MODE", "unbounded", "PLANNER_MODE"),
        ("PLANNER_TIMEOUT_S", "21", "PLANNER_TIMEOUT_S"),
        ("ANTHROPIC_BASE_URL", "ftp://planner.invalid", "ANTHROPIC_BASE_URL"),
    ],
)
def test_settings_rejects_invalid_planner_configuration(
    tmp_path, monkeypatch, name, value, message
):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text("version: 1\n", encoding="utf-8")
    monkeypatch.setenv("OWNER_POLICY_PATH", str(policy_path))
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=message):
        Settings.from_env(root=tmp_path)


def test_auto_booking_policy_proposes_without_creating_a_hold(tmp_path):
    world = make_world(
        tmp_path,
        owner_policy=OwnerPolicy(auto_booking_enabled=False),
    )
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Meeting request",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
        }
    )

    summary = asyncio.run(world.orchestrator.handle(envelope))

    assert summary.decision == "PROPOSE"
    assert summary.outcome == "PROPOSED"
    assert not any(
        event["type"] == "tool_call" and event["payload"]["tool"] == "calendar.create_hold"
        for event in world.bus.store.events(summary.run_id)
    )


def test_owner_policy_caps_booking_at_gateway(tmp_path):
    world = make_world(
        tmp_path,
        owner_policy=OwnerPolicy(max_attendees=1, max_duration_min=60),
    )
    envelope = world.ingest(
        {"from": "dana@company.com", "subject": "Request", "body": "Meet tomorrow."}
    )
    action = new_action(
        "run_policy_test",
        "act",
        "calendar.confirm_event",
        {
            "event_id": "event_owned",
            "start_utc": "2030-01-02T10:00:00+00:00",
            "end_utc": "2030-01-02T11:00:00+00:00",
            "attendees": ["a@company.com", "b@company.com"],
            "agent_tag": "meetingpilot",
        },
        envelope.message_id,
    )

    result = asyncio.run(
        world.orchestrator.gateway.execute(
            action, world.orchestrator.runtime, envelope
        )
    )

    assert result.decision.verdict == "GATE"
    assert result.decision.rule_ids == ["P5"]


@pytest.mark.parametrize(
    ("policy", "args", "verdict"),
    [
        (
            OwnerPolicy(auto_book_domains=("example.com",)),
            {
                "event_id": "event_owned",
                "start_utc": "2030-01-02T10:00:00+00:00",
                "end_utc": "2030-01-02T10:30:00+00:00",
                "attendees": ["dana@company.com"],
                "agent_tag": "meetingpilot",
            },
            "BLOCK",
        ),
        (
            OwnerPolicy(max_duration_min=30),
            {
                "event_id": "event_owned",
                "start_utc": "2030-01-02T10:00:00+00:00",
                "end_utc": "2030-01-02T11:00:00+00:00",
                "attendees": ["dana@company.com"],
                "agent_tag": "meetingpilot",
            },
            "BLOCK",
        ),
    ],
)
def test_owner_policy_domain_and_duration_limits_are_enforced_at_gateway(
    tmp_path, policy, args, verdict
):
    world = make_world(tmp_path, owner_policy=policy)
    envelope = world.ingest(
        {"from": "dana@company.com", "subject": "Request", "body": "Meet tomorrow."}
    )
    action = new_action(
        "run_policy_test",
        "act",
        "calendar.confirm_event",
        args,
        envelope.message_id,
    )

    result = asyncio.run(
        world.orchestrator.gateway.execute(
            action, world.orchestrator.runtime, envelope
        )
    )

    assert result.decision.verdict == verdict
    assert result.decision.rule_ids == ["P5"]


def test_owner_policy_can_disable_holding_replies(tmp_path):
    world = make_world(
        tmp_path,
        owner_policy=OwnerPolicy(
            always_defer_senders=("ceo@company.com",),
            send_holding_reply=False,
        ),
    )
    envelope = world.ingest(
        {
            "from": "ceo@company.com",
            "subject": "Board sync",
            "body": "Can we meet {{D1_1000}} for 30 minutes?",
        }
    )

    summary = asyncio.run(world.orchestrator.handle(envelope))

    assert summary.outcome == "DEFERRED"
    assert not list(world.settings.outbox_dir.glob("*.eml"))
    assert list(world.settings.drafts_dir.glob("*.eml"))
    [item] = world.bus.store.list_deferred_items()
    assert item["payload"]["holding_reply_sent"] is False
    assert item["payload"]["draft_created"] is True

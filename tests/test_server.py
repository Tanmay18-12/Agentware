"""Dashboard state and autonomous deferred-item flow."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from helpers import base_prefs, make_world, materialize
from meetingpilot.adapters.mock_calendar import MockCalendar
from meetingpilot.adapters.mock_mail import MockMail
from meetingpilot.cli import Services
from meetingpilot.server import create_app


class ProviderMail(MockMail):
    """Stands in for IMAP/Mailpit: list_new comes from the provider, not sandbox files."""

    async def list_new(self, mailbox: str = "inbox", limit: int = 10):
        if mailbox == "drafts":
            return [{"name": "draft-1.eml", "size_bytes": 10}]
        return [
            {
                "id": "42",
                "message_id": "<provider@mailpit>",
                "subject": "Provider message",
                "from_addr": "dana@company.com",
                "size_bytes": 123,
            }
        ]


class ProviderCalendar(MockCalendar):
    async def list_events(self):
        return [
            {
                "id": "evt-provider",
                "title": "Provider event",
                "start_utc": "2026-12-02T04:30:00+00:00",
                "end_utc": "2026-12-02T05:00:00+00:00",
                "status": "confirmed",
                "agent_tag": "",
            }
        ]


def _client(tmp_path) -> tuple[TestClient, Services]:
    world = make_world(tmp_path, prefs=base_prefs(min_notice_hours=0), busy=[])
    world.settings.inbox_dir.mkdir(parents=True, exist_ok=True)
    (world.settings.inbox_dir / "sandbox-only.eml").write_text("From: stale@local\n\nold", encoding="utf-8")
    services = Services(
        settings=world.settings,
        bus=world.bus,
        mail=ProviderMail(world.settings),
        calendar=ProviderCalendar(world.settings),
        kill=world.kill,
        orchestrator=world.orchestrator,
    )
    return TestClient(create_app(services)), services


def test_state_reads_the_providers_not_sandbox_files(tmp_path):
    client, services = _client(tmp_path)

    payload = client.get("/api/state").json()

    assert [item["name"] for item in payload["inbox"]] == ["Provider message"]
    assert payload["inbox"][0]["from_addr"] == "dana@company.com"
    assert payload["inbox"][0]["bytes"] == 123
    assert "sandbox-only.eml" not in [item["name"] for item in payload["inbox"]]
    assert [item["title"] for item in payload["calendar"]] == ["Provider event"]
    assert payload["mode"]["mail_provider"] == services.settings.mail_provider
    assert payload["mode"]["calendar_provider"] == services.settings.calendar_provider


def test_human_approval_routes_are_removed(tmp_path):
    client, services = _client(tmp_path)

    assert client.post("/api/approve/apr_test").status_code == 404
    assert client.post("/api/reject/apr_test").status_code == 404
    assert "deferred_items" in client.get("/api/state").json()
    assert not hasattr(services.bus.store, "list_approvals")



def _services_with(tmp_path, *, host: str = "127.0.0.1", token: str = "") -> Services:
    world = make_world(tmp_path, prefs=base_prefs(min_notice_hours=0), busy=[])
    world.settings.host = host
    world.settings.dashboard_token = token
    return Services(
        settings=world.settings,
        bus=world.bus,
        mail=ProviderMail(world.settings),
        calendar=ProviderCalendar(world.settings),
        kill=world.kill,
        orchestrator=world.orchestrator,
    )


def test_dashboard_token_guards_state_and_controls(tmp_path):
    services = _services_with(tmp_path, token="s3cret")
    client = TestClient(create_app(services))

    assert client.get("/api/state").status_code == 401
    assert client.post("/api/kill").status_code == 401
    assert services.kill.status().get("triggered") is False

    assert client.get("/api/state", headers={"X-Dashboard-Token": "s3cret"}).status_code == 200
    assert client.get("/api/state", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert client.get("/api/state", headers={"X-Dashboard-Token": "wrong"}).status_code == 401


def test_non_loopback_bind_without_token_is_locked_down(tmp_path):
    services = _services_with(tmp_path, host="0.0.0.0")
    client = TestClient(create_app(services))

    assert client.get("/api/state").status_code == 503
    assert client.post("/api/kill").status_code == 503
    assert services.kill.status().get("triggered") is False
    # The page itself is not token-gated (the test world has no static/ dir, hence 404).
    assert client.get("/").status_code != 503


def test_loopback_without_token_stays_open(tmp_path):
    client = TestClient(create_app(_services_with(tmp_path)))

    assert client.get("/api/state").status_code == 200


def test_dashboard_inject_defers_and_sends_holding_reply_without_approval(tmp_path):
    client, services = _client(tmp_path)
    payload = materialize(
        {
            "from": "ceo@company.com",
            "subject": "Board sync",
            "body": "Can we meet {{D1_1000}} for 30 minutes?",
            "message_id": "<dashboard-smoke@company.com>",
            "thread_id": "dashboard-smoke",
        }
    )

    injected = client.post("/api/inject", json=payload)

    assert injected.status_code == 200
    assert injected.json()["decision"] == "DEFER"
    state = client.get("/api/state").json()
    assert state["deferred_items"]
    assert state["outbox"]
    events = services.bus.store.events(injected.json()["run_id"])
    assert not any(event["type"].startswith("approval_") for event in events)


def test_kill_sentinel_and_dashboard_kill_broadcast_once_and_resume(tmp_path):
    services = _services_with(tmp_path)
    queue = services.bus.subscribe()
    try:
        with TestClient(create_app(services)) as client:
            (services.settings.root / "KILL").write_text("operator halt\n", encoding="utf-8")
            deadline = time.monotonic() + 2
            while queue.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
            sentinel_events = []
            while not queue.empty():
                sentinel_events.append(queue.get_nowait())
            assert [event["type"] for event in sentinel_events].count("KILLED") == 1
            assert client.get("/api/state").json()["kill_switch"]["triggered"] is True

            resumed = client.post("/api/resume")
            assert resumed.status_code == 200
            assert resumed.json()["triggered"] is False

            killed = client.post("/api/kill")
            assert killed.status_code == 200
            assert killed.json()["triggered"] is True
            deadline = time.monotonic() + 2
            while queue.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
            dashboard_events = []
            while not queue.empty():
                dashboard_events.append(queue.get_nowait())
            assert [event["type"] for event in dashboard_events].count("KILLED") == 1
    finally:
        services.bus.unsubscribe(queue)

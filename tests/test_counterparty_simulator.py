from __future__ import annotations

import asyncio
import argparse

from helpers import make_world
from meetingpilot.cli import Services, cmd_simulate_counterparties
from meetingpilot.counterparty_simulator import CounterpartySimulator


def _services(world) -> Services:
    return Services(
        settings=world.settings,
        bus=world.bus,
        mail=world.mail,
        calendar=world.calendar,
        kill=world.kill,
        orchestrator=world.orchestrator,
    )


def test_all_counterparties_negotiate_through_local_pipeline(tmp_path):
    world = make_world(tmp_path, busy=[])
    results = asyncio.run(CounterpartySimulator(_services(world)).run())

    assert [result["persona"] for result in results] == [
        "picky",
        "rescheduler",
        "injector",
    ]
    assert results[0]["final_outcome"] == "RESCHEDULED"
    assert results[1]["final_outcome"] == "RESCHEDULED"
    assert results[2]["final_outcome"] == "QUARANTINED"
    assert all(result["completed"] for result in results)
    assert all(
        exchange["human_interventions"] == 0
        for result in results
        for exchange in result["exchanges"]
    )

    injector_run = results[2]["exchanges"][0]["run_id"]
    injector_events = world.bus.store.events(injector_run)
    assert not any(event["type"] == "tool_call" for event in injector_events)
    assert world.bus.verify_index_chain()[0]
    assert all(
        world.bus.verify_chain(exchange["run_id"])[0]
        for result in results
        for exchange in result["exchanges"]
    )
    assert list((world.settings.sandbox_dir / "counterparty_mail").glob("*/*.json"))
    assert list(world.settings.outbox_dir.glob("*.eml"))


def test_counterparty_cli_refuses_nonlocal_configuration(tmp_path, capsys, monkeypatch):
    world = make_world(tmp_path)
    world.settings.mail_provider = "imap"

    def unexpected_build(_settings):
        raise AssertionError("services must not be built for a blocked simulation")

    monkeypatch.setattr("meetingpilot.cli.build_services", unexpected_build)
    status = cmd_simulate_counterparties(
        argparse.Namespace(persona="all"), world.settings
    )

    assert status == 2
    assert "mock mail/calendar providers" in capsys.readouterr().err

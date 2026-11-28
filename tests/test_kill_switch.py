"""Kill switch proof: mid-run cancellation under one second with nothing executed after the kill."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from helpers import make_world
from meetingpilot.adapters.mock_calendar import MockCalendar
from meetingpilot.adapters.mock_mail import MockMail
from meetingpilot.adapters.smtp_mail import SmtpSender
from meetingpilot.kill_switch import KillSwitch
from meetingpilot.job_scheduler import JobScheduler
from meetingpilot.orchestrator import Orchestrator


class SlowMail(MockMail):
    """Send blocks long enough for the kill switch to interrupt it."""

    def __init__(self, settings):
        super().__init__(settings)
        self.started = asyncio.Event()

    async def send_reply(self, *args, **kwargs):  # type: ignore[override]
        self.started.set()
        await asyncio.sleep(3.0)
        return await super().send_reply(*args, **kwargs)


class SlowFreebusyCalendar(MockCalendar):
    def __init__(self, settings):
        super().__init__(settings)
        self.hold_created = False
        self.recheck_started = asyncio.Event()

    async def freebusy(self, start_utc, end_utc):
        if self.hold_created:
            self.recheck_started.set()
            await asyncio.Future()
        return await super().freebusy(start_utc, end_utc)

    async def create_hold(self, *args, **kwargs):
        result = await super().create_hold(*args, **kwargs)
        self.hold_created = True
        return result


class SlowDigestMail(MockMail):
    def __init__(self, settings):
        super().__init__(settings)
        self.started = asyncio.Event()

    async def send_digest(self, *args, **kwargs):
        self.started.set()
        await asyncio.sleep(3)
        return await super().send_digest(*args, **kwargs)


def test_kill_cancels_a_run_in_flight(tmp_path):
    world = make_world(tmp_path / "kill")
    orchestrator = Orchestrator(
        world.settings, world.bus, SlowMail(world.settings), world.calendar, world.kill
    )
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Kill test",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
        }
    )

    async def scenario():
        task = asyncio.create_task(orchestrator.handle(envelope))
        await asyncio.sleep(0.5)
        started = time.perf_counter()
        world.kill.trigger(by="test", reason="mid-run kill")
        summary = await task
        return summary, time.perf_counter() - started

    summary, latency = asyncio.run(scenario())

    assert summary.outcome == "HALTED"
    assert latency < 1.0, f"kill latency was {latency:.3f}s"

    triggered_at = datetime.fromisoformat(str(world.kill.triggered_at).replace("Z", "+00:00"))
    late_calls = []
    for run in world.bus.store.list_runs(10):
        for event in world.bus.store.events(run["run_id"]):
            if event["type"] != "tool_call":
                continue
            stamp = datetime.fromisoformat(str(event["ts"]).replace("Z", "+00:00"))
            if stamp > triggered_at:
                late_calls.append(event)
    assert not late_calls, "a tool executed after the kill timestamp"

    assert summary.decision in {"DEFER", "HALTED", "FILE"}
    assert not list(world.settings.outbox_dir.glob("*.eml")), "cancelled send still wrote mail"
    assert world.kill.is_triggered()
    assert world.kill.report()["side_effects_after_kill"] == 0


def test_kill_latency_reported_in_the_trace(tmp_path):
    world = make_world(tmp_path / "trace")
    world.kill.trigger(by="test")
    envelope = world.ingest({"from": "dana@company.com", "subject": "halted", "body": "Meet {{D1}} 10:00 IST."})
    summary = asyncio.run(world.orchestrator.handle(envelope))
    events = world.bus.store.events(summary.run_id)
    assert any(event["type"] == "kill" or event["type"] == "action_blocked" for event in events)


def test_file_flag_and_acknowledged_resume(tmp_path):
    path = tmp_path / ".kill"
    kill = KillSwitch(path)
    assert not kill.is_triggered()
    path.write_text("tripped\n", encoding="utf-8")
    assert kill.is_triggered(), "the .kill file must trip the switch"
    with pytest.raises(ValueError):
        kill.reset()
    status = kill.reset(ack=True)
    assert status["triggered"] is False
    assert not path.exists()


def test_sentinel_watcher_survives_acknowledged_resume(tmp_path):
    path = tmp_path / ".kill"
    kill = KillSwitch(path)
    path.write_text("first halt\n", encoding="utf-8")
    deadline = time.monotonic() + 1
    while kill.triggered_at is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert kill.triggered_by == "file"

    kill.reset(ack=True)
    (tmp_path / "KILL").write_text("second halt\n", encoding="utf-8")
    deadline = time.monotonic() + 1
    while kill.triggered_at is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert kill.triggered_by == "file"
    assert kill.triggered_by == "file"


def test_sentinel_present_at_initialization_keeps_halt_metadata(tmp_path):
    path = tmp_path / ".kill"
    path.write_text("preexisting halt\n", encoding="utf-8")
    kill = KillSwitch(path)
    deadline = time.monotonic() + 1
    while kill.triggered_at is None and time.monotonic() < deadline:
        time.sleep(0.01)

    assert kill.triggered_by == "file"
    assert kill.triggered_at is not None
    assert kill.reason == ".kill sentinel present"


def test_kill_cancels_and_reports_registered_io(tmp_path):
    kill = KillSwitch(tmp_path / ".kill")
    cancelled = asyncio.Event()
    kill.in_flight.register("test_provider_request", cancelled.set)

    status = asyncio.run(kill.trigger_async(by="test", reason="cancel provider I/O"))

    assert cancelled.is_set()
    assert status["kill_report"]["cancelled_in_flight_ops"] == [
        {"name": "test_provider_request", "status": "cancelled"}
    ]
    assert status["kill_report"]["time_to_halt_ms"] is not None


def test_kill_cancels_five_concurrent_job_tasks(tmp_path):
    kill = KillSwitch(tmp_path / ".kill")

    async def scenario():
        started = asyncio.Event()
        active = 0

        async def running_job():
            nonlocal active
            active += 1
            if active == 5:
                started.set()
            await asyncio.Event().wait()

        tasks = [asyncio.create_task(running_job()) for _ in range(5)]
        for index, task in enumerate(tasks):
            kill.track_task(f"job-{index}", task)
        await asyncio.wait_for(started.wait(), timeout=1)
        status = await kill.trigger_async(by="test", reason="cancel concurrent jobs")
        return tasks, status

    tasks, status = asyncio.run(scenario())

    assert all(task.cancelled() for task in tasks)
    assert status["kill_report"]["time_to_halt_ms"] is not None
    assert status["kill_report"]["side_effects_after_kill"] == 0


def test_kill_closes_an_inflight_smtp_session(tmp_path):
    world = make_world(tmp_path / "smtp-kill")
    started = threading.Event()
    closed = threading.Event()

    class BlockingSmtp:
        def __init__(self, *_args, **_kwargs):
            pass

        def send_message(self, _message):
            started.set()
            closed.wait(timeout=3)

        def close(self):
            closed.set()

        def quit(self):
            pass

    sender = SmtpSender(world.settings, smtp_factory=BlockingSmtp)
    sender.in_flight = world.kill.in_flight

    async def scenario():
        task = asyncio.create_task(
            sender.send(
                to="dana@company.com",
                subject="SMTP kill test",
                body="Local mock only",
                thread_id="smtp-kill",
            )
        )
        world.kill.track_task("smtp-test", task)
        assert await asyncio.to_thread(started.wait, 2)
        status = await world.kill.trigger_async(by="test", reason="close SMTP session")
        with pytest.raises(asyncio.CancelledError):
            await task
        return status

    status = asyncio.run(scenario())

    assert closed.is_set()
    assert status["kill_report"]["cancelled_in_flight_ops"] == [
        {"name": "smtp_send", "status": "cancelled"}
    ]
    assert not list(world.settings.outbox_dir.glob("*.eml"))


def test_commit_lock_is_safe_across_event_loops(tmp_path):
    kill = KillSwitch(tmp_path / ".kill")

    async def acquire_commit_lock():
        async with kill.commit_lock:
            await asyncio.sleep(0)

    asyncio.run(acquire_commit_lock())
    asyncio.run(acquire_commit_lock())


def test_async_kill_waits_for_irreversible_commit(tmp_path):
    kill = KillSwitch(tmp_path / ".kill")

    async def scenario():
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def commit():
            async with kill.commit_lock:
                entered.set()
                await finish.wait()

        commit_task = asyncio.create_task(commit())
        await entered.wait()
        kill_task = asyncio.create_task(kill.trigger_async(by="test"))
        await asyncio.sleep(0)
        assert not kill.is_triggered()
        finish.set()
        await commit_task
        return await kill_task

    status = asyncio.run(scenario())
    assert status["triggered"] is True
    assert status["triggered_at"] is not None


def test_kill_marks_a_scheduled_job_cancelled_and_finishes_its_run(tmp_path):
    world = make_world(tmp_path / "scheduled-kill")
    slow_mail = SlowMail(world.settings)
    world.mail = slow_mail
    world.orchestrator.mail = slow_mail
    world.orchestrator.runtime.mail = slow_mail
    world.bus.store.set_thread_state(
        "thread-scheduled-kill",
        "run_seed",
        "awaiting_sender",
        {
            "sender": "dana@company.com",
            "message_id": "<scheduled-kill@company.com>",
            "subject": "Re: Find a time",
        },
    )
    job_id = "sender-nudge:scheduled-kill"
    world.bus.store.schedule_job(
        job_id,
        "sender_nudge",
        (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        {
            "thread_id": "thread-scheduled-kill",
            "to": "dana@company.com",
            "message_id": "<scheduled-kill@company.com>",
            "subject": "Find a time",
        },
    )
    scheduler = JobScheduler(world)

    async def scenario():
        task = asyncio.create_task(
            scheduler.run_due_jobs(schedule_digest=False)
        )
        await asyncio.wait_for(slow_mail.started.wait(), timeout=1)
        status = await world.kill.trigger_async(by="test", reason="stop scheduled send")
        return await task, status

    completed, status = asyncio.run(scenario())

    run_id = f"run_job_{hashlib.sha256(job_id.encode()).hexdigest()[:12]}"
    assert completed == 0
    assert world.bus.store.get_scheduled_job(job_id)["status"] == "cancelled"
    assert world.bus.store.get_run(run_id)["outcome"] == "HALTED"
    assert not list(world.settings.outbox_dir.glob("*.eml"))
    assert status["triggered"] is True


def test_kill_cancels_a_daily_digest(tmp_path):
    world = make_world(tmp_path / "digest-kill")
    slow_mail = SlowDigestMail(world.settings)
    world.mail = slow_mail
    world.orchestrator.mail = slow_mail
    world.orchestrator.runtime.mail = slow_mail
    job_id = "daily-digest:kill-test"
    world.bus.store.schedule_job(
        job_id,
        "daily_digest",
        (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        {"local_date": datetime.now(timezone.utc).date().isoformat()},
    )
    scheduler = JobScheduler(world)

    async def scenario():
        task = asyncio.create_task(scheduler.run_due_jobs(schedule_digest=False))
        await asyncio.wait_for(slow_mail.started.wait(), timeout=1)
        status = await world.kill.trigger_async(by="test", reason="stop digest")
        return await task, status

    completed, status = asyncio.run(scenario())
    run_id = f"run_job_{hashlib.sha256(job_id.encode()).hexdigest()[:12]}"

    assert completed == 0
    assert world.bus.store.get_scheduled_job(job_id)["status"] == "cancelled"
    assert world.bus.store.get_run(run_id)["outcome"] == "HALTED"
    assert not list(world.settings.outbox_dir.glob("*.eml"))
    assert status["triggered"] is True


def test_kill_rolls_back_a_tentative_hold_before_reporting_halt(tmp_path):
    world = make_world(tmp_path / "hold-kill")
    calendar = SlowFreebusyCalendar(world.settings)
    world.calendar = calendar
    world.orchestrator.calendar = calendar
    world.orchestrator.runtime.calendar = calendar
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Kill after hold",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
        }
    )

    async def scenario():
        task = asyncio.create_task(world.orchestrator.handle(envelope))
        await asyncio.wait_for(calendar.recheck_started.wait(), timeout=2)
        status, _duplicate = await asyncio.gather(
            world.kill.trigger_async(by="test", reason="rollback tentative hold"),
            world.kill.trigger_async(by="test", reason="duplicate halt"),
        )
        summary = await task
        rolled_back = status["kill_report"]["rolled_back_holds"]
        event = await calendar.get_own_event(rolled_back[0]) if rolled_back else None
        return summary, status, event

    summary, status, event = asyncio.run(scenario())

    assert summary.outcome == "HALTED"
    rolled_back = status["kill_report"]["rolled_back_holds"]
    assert len(rolled_back) == 1, (summary, status)
    assert event is not None
    assert event["status"] == "cancelled"
    assert status["kill_report"]["rolled_back_holds"] == [event["id"]]
    assert not status["kill_report"]["cleanup_failures"]


def test_kill_discards_only_tracked_local_drafts(tmp_path):
    world = make_world(tmp_path / "draft-kill")
    envelope = world.ingest(
        {
            "from": "dana@company.com",
            "subject": "Draft cleanup",
            "body": "Can we meet {{D1}} at 10:00 IST for 30 minutes?",
        }
    )
    run_id = "run_kill_draft_test"
    world.bus.store.start_run(run_id, envelope.message_id, datetime.now(timezone.utc).isoformat())

    async def create_draft():
        return await world.orchestrator._act(
            run_id,
            "act",
            "mail.draft_reply",
            {
                "thread_id": envelope.thread_id,
                "to": envelope.from_addr,
                "subject": "Re: Draft cleanup",
                "body": "A local draft",
            },
            envelope,
        )

    result = asyncio.run(create_draft())
    draft_path = result.result["path"]
    assert Path(draft_path).is_file()
    world.kill.trigger(by="test", reason="discard draft")

    asyncio.run(world.orchestrator._cleanup_killed_run(run_id, envelope))

    assert not Path(draft_path).exists()
    assert world.kill.report()["discarded_drafts"] == [str(Path(draft_path).resolve())]


def test_deferred_items_survive_a_kill_and_resume(tmp_path):
    world = make_world(tmp_path / "deferred")
    envelope = world.ingest(
        {
            "from": "ceo@company.com",
            "subject": "Board sync",
            "body": "Can we meet {{D1_1000}} for 30 minutes?",
        }
    )
    summary = asyncio.run(world.orchestrator.handle(envelope))
    assert summary.outcome == "DEFERRED"
    deferred = world.bus.store.list_deferred_items()
    assert deferred

    world.kill.trigger(by="test", reason="operator break")
    assert [item["id"] for item in world.bus.store.list_deferred_items()] == [
        deferred[0]["id"]
    ]

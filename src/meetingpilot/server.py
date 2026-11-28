"""FastAPI dashboard: state snapshot, SSE stream, kill/resume, owner digest and simulation."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .cli import Services, build_services
from .config import Settings
from .job_scheduler import JobScheduler

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def is_loopback_host(host: str) -> bool:
    """True when the dashboard is only reachable from this machine."""
    return (host or "").strip().strip("[]").lower() in LOOPBACK_HOSTS


def _simulation_allowed(settings: Settings) -> bool:
    return (
        settings.mock_mode
        and settings.llm_mode in {"cassette", "stub"}
        and settings.planner_mode == "off"
        and settings.mail_provider == "mock"
        and settings.calendar_provider == "mock"
    )


def _recent_audit_events(services: Services) -> list[dict[str, Any]]:
    allowed_fields = {
        "tool_call": ("tool", "ok", "risk_tier"),
        "policy_decision": ("tool", "verdict", "rule_ids", "explanation"),
        "decision": ("kind", "reasons"),
        "tool_cancelled": ("tool", "reason"),
        "policy_violation": ("tool", "detail"),
    }
    rows = []
    for run in services.bus.store.list_runs(20):
        for event in services.bus.store.events(run["run_id"]):
            fields = allowed_fields.get(event["type"])
            if fields is None:
                continue
            payload = event.get("payload") or {}
            rows.append(
                {
                    "seq": event["seq"],
                    "ts": event["ts"],
                    "run_id": event["run_id"],
                    "step_id": event["step_id"],
                    "type": event["type"],
                    "payload": {key: payload[key] for key in fields if key in payload},
                }
            )
    return sorted(rows, key=lambda event: (event["ts"], event["run_id"], event["seq"]))[-80:]


def _thread_rows(services: Services) -> list[dict[str, Any]]:
    visible_fields = (
        "subject",
        "sender",
        "start_utc",
        "question",
        "pending_question",
        "reasons",
    )
    return [
        {
            "thread_id": row["thread_id"],
            "run_id": row["run_id"],
            "status": row["status"],
            "updated_at": row["updated_at"],
            "payload": {
                key: row["payload"][key]
                for key in visible_fields
                if key in row["payload"]
            },
        }
        for row in services.bus.store.list_thread_states(limit=40)
    ]


async def _state(services: Services) -> dict[str, Any]:
    settings = services.settings
    store = services.bus.store
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    owner_tz = ZoneInfo(settings.prefs.owner_tz)
    local_today = datetime.now(owner_tz).date()
    day_start = datetime.combine(local_today, datetime.min.time(), tzinfo=owner_tz)
    day_end = day_start + timedelta(days=1)
    triage_rows = store.list_triage(
        day_start.astimezone(timezone.utc).isoformat(),
        day_end.astimezone(timezone.utc).isoformat(),
    )
    triage_counts: dict[str, int] = {}
    for row in triage_rows:
        triage_counts[row["category"]] = triage_counts.get(row["category"], 0) + 1
    jobs = store.list_scheduled_jobs(("pending", "running", "failed"))
    runs = store.list_runs(20)
    autonomy = store.autonomy_metrics()
    return {
        "kill_switch": services.kill.status(),
        "runs": runs,
        "totals": {
            "runs": autonomy["runs"],
            "minutes_saved": round(store.total("minutes_saved"), 1),
            "cost_today_usd": round(store.total(f"cost:{today}"), 4),
            "cost_per_run_cap_usd": settings.prefs.cost_per_run_usd,
            "sends": int(store.total("sends")),
            "bookings": int(store.total("bookings")),
            "violations": int(store.total("violations")),
            "human_interventions": autonomy["human_interventions"],
        },
        "autonomy": {
            **autonomy,
            "human_action_free_run_pct": round(
                100 * autonomy["autonomous_runs"] / autonomy["runs"]
            )
            if autonomy["runs"]
            else 0,
        },
        "audit_events": _recent_audit_events(services),
        "recent_event_timestamps": store.recent_event_timestamps(10),
        "threads": _thread_rows(services),
        "deferred_items": store.list_deferred_items(),
        "triage_today": triage_counts,
        "scheduled_jobs": [
            {key: job[key] for key in ("id", "kind", "due_at", "status")}
            for job in jobs
        ],
        "inbox": await _mail_rows_for(services, "inbox"),
        "samples": _listing(settings.sandbox_dir / "inbox_samples"),
        "outbox": _outbox(settings.outbox_dir),
        "drafts": await _mail_rows_for(services, "drafts"),
        "calendar": await _calendar(services),
        "mode": {
            "mock_mode": settings.mock_mode,
            "llm_mode": settings.llm_mode,
            "mail_provider": settings.mail_provider,
            "calendar_provider": settings.calendar_provider,
            "simulation_allowed": _simulation_allowed(settings),
        },
    }


def _listing(folder: Path) -> list[dict[str, Any]]:
    if not folder.is_dir():
        return []
    return [
        {"name": path.name, "bytes": path.stat().st_size}
        for path in sorted(folder.glob("*"))
        if path.is_file()
    ]


def _outbox(folder: Path) -> list[dict[str, Any]]:
    messages = []
    if folder.is_dir():
        for path in sorted(folder.glob("*.eml")):
            text = path.read_text(encoding="utf-8", errors="ignore")
            body = text.split("\n\n", 1)[-1][:400]
            messages.append({"name": path.name, "preview": body, "bytes": len(text)})
    return messages


def _mail_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize a provider listing (mock paths, IMAP/Mailpit headers) for the dashboard."""
    return [
        {
            "name": str(item.get("subject") or item.get("name") or item.get("id") or "(no subject)"),
            "bytes": int(item.get("size_bytes") or item.get("bytes") or 0),
            "from_addr": str(item.get("from_addr") or ""),
            "id": str(item.get("id") or ""),
        }
        for item in items
    ]


async def _mail_rows_for(services: Services, mailbox: str) -> list[dict[str, Any]]:
    try:
        return _mail_rows(await services.mail.list_new(mailbox, 20))
    except Exception:
        # A provider outage must not take the dashboard down.
        return []


async def _calendar(services: Services) -> list[dict[str, Any]]:
    try:
        events = await services.calendar.list_events()
    except Exception:
        return []
    return [
        {
            "id": str(event.get("id") or event.get("event_id") or ""),
            "title": str(event.get("title") or ""),
            "start_utc": str(event.get("start_utc") or ""),
            "end_utc": str(event.get("end_utc") or ""),
            "status": str(event.get("status") or ""),
            "agent_tag": str(event.get("agent_tag") or ""),
        }
        for event in events
    ]


def create_app(services: Services | None = None, settings: Settings | None = None) -> FastAPI:
    services = services or build_services(settings)
    last_kill_broadcast: list[str | None] = [None]

    def broadcast_killed() -> None:
        status = services.kill.status()
        if not status["triggered"]:
            last_kill_broadcast[0] = None
            return
        triggered_at = status["triggered_at"]
        if triggered_at == last_kill_broadcast[0]:
            return
        run_id = f"kill_{uuid.uuid4().hex[:12]}"
        services.bus.emit(run_id, "kill", "KILLED", status["kill_report"] or {})
        last_kill_broadcast[0] = triggered_at

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        scheduler = JobScheduler(services)
        stop = asyncio.Event()
        wake_scheduler = asyncio.Event()

        async def run_scheduler() -> None:
            while not stop.is_set():
                if not services.kill.is_triggered():
                    try:
                        await scheduler.run_due_jobs()
                    except Exception:
                        logger.exception("scheduler iteration failed")
                try:
                    await asyncio.wait_for(wake_scheduler.wait(), timeout=30)
                except asyncio.TimeoutError:
                    continue
                wake_scheduler.clear()

        async def monitor_kill() -> None:
            was_triggered = False
            while not stop.is_set():
                triggered = services.kill.is_triggered()
                if triggered:
                    if not was_triggered:
                        await services.kill.trigger_async(
                            by=services.kill.triggered_by or "file",
                            reason=services.kill.reason or "kill sentinel detected",
                        )
                    broadcast_killed()
                elif was_triggered:
                    wake_scheduler.set()
                    broadcast_killed()
                was_triggered = triggered
                try:
                    await asyncio.wait_for(stop.wait(), timeout=0.05)
                except asyncio.TimeoutError:
                    continue

        task = asyncio.create_task(run_scheduler())
        monitor_task = asyncio.create_task(monitor_kill())
        try:
            yield
        finally:
            stop.set()
            task.cancel()
            monitor_task.cancel()
            await asyncio.gather(task, monitor_task, return_exceptions=True)

    app = FastAPI(title="MeetingPilot", version="0.1.0", lifespan=lifespan)
    token = (services.settings.dashboard_token or "").strip()
    # An exposed dashboard can send mail and book events: without a token it stays closed.
    locked_down = not token and not is_loopback_host(services.settings.host)

    @app.middleware("http")
    async def require_dashboard_token(request: Request, call_next):
        path = request.url.path
        if path != "/events" and not path.startswith("/api/"):
            return await call_next(request)
        if locked_down:
            return JSONResponse(
                {"detail": "dashboard locked: set DASHBOARD_TOKEN when HOST is not loopback"},
                status_code=503,
            )
        if token:
            provided = (
                request.headers.get("x-dashboard-token")
                or request.query_params.get("token")
                or ""
            )
            authorization = request.headers.get("authorization") or ""
            if not provided and authorization.lower().startswith("bearer "):
                provided = authorization[7:].strip()
            if not hmac.compare_digest(provided, token):
                return JSONResponse({"detail": "invalid or missing dashboard token"}, status_code=401)
        return await call_next(request)

    static_dir = services.settings.root / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/")
    async def index() -> FileResponse:
        page = static_dir / "index.html"
        if not page.is_file():
            raise HTTPException(status_code=404, detail="dashboard not found")
        return FileResponse(page)

    @app.get("/api/state")
    async def state() -> JSONResponse:
        return JSONResponse(await _state(services))

    @app.get("/events")
    async def events(request: Request) -> StreamingResponse:
        queue = services.bus.subscribe()

        async def stream():
            try:
                yield _sse({"type": "state", "payload": await _state(services)})
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=10.0)
                    except (asyncio.TimeoutError, TimeoutError):
                        yield ": ping\n\n"
                        continue
                    yield _sse(item)
            finally:
                services.bus.unsubscribe(queue)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/kill")
    async def kill() -> JSONResponse:
        status = await services.kill.trigger_async(by="dashboard", reason="KILL button")
        broadcast_killed()
        return JSONResponse(status)

    @app.post("/api/resume")
    async def resume() -> JSONResponse:
        try:
            services.kill.reset(ack=True)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        broadcast_killed()
        return JSONResponse(services.kill.status())

    @app.post("/api/inject")
    async def inject(request: Request) -> JSONResponse:
        if not _simulation_allowed(services.settings):
            raise HTTPException(
                status_code=403,
                detail=(
                    "dashboard simulations require MOCK_MODE=1, cassette/stub LLM, "
                    "mock mail/calendar providers, and PLANNER_MODE=off"
                ),
            )
        payload = await request.json()
        from .pipeline.ingest import Ingest

        try:
            if "name" in payload and "body" not in payload:
                path = services.settings.sandbox_dir / "inbox_samples" / str(payload["name"])
                summary = await services.orchestrator.handle_path(path)
            else:
                envelope = Ingest(services.settings, services.bus.store).from_dict(payload)
                summary = await services.orchestrator.handle(envelope)
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return JSONResponse(summary.as_dict())

    return app


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, default=str)}\n\n"


# Convenience for ``uvicorn meetingpilot.server:app``
app = create_app()

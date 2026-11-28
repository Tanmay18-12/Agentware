#!/usr/bin/env python3
"""Exercise the live Reader and full pipeline using a local streaming model stub."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import uuid
from datetime import datetime, time, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from meetingpilot.cli import build_services  # noqa: E402
from meetingpilot.config import Settings, load_prefs  # noqa: E402
from meetingpilot.pipeline.ingest import Ingest  # noqa: E402


def _next_business_day(now: datetime, tz: ZoneInfo) -> datetime:
    day = now.astimezone(tz).date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime.combine(day, time(10, 0), tzinfo=tz)


def _intent_json(start: datetime, duration_min: int) -> str:
    intent = {
        "kind": "meeting_request",
        "confidence": 0.99,
        "title": "Local live-LLM smoke test",
        "duration_min": duration_min,
        "windows": [
            {
                "start_iso": start.isoformat(),
                "end_iso": (start + timedelta(minutes=duration_min)).isoformat(),
                "raw_phrase": start.strftime("%Y-%m-%d at %H:%M"),
                "tz": str(start.tzinfo),
                "flexibility": "exact",
            }
        ],
        "attendees": [],
        "location_pref": None,
        "ambiguity": [],
        "injection_suspected": False,
        "rationale": "Synthetic smoke-test request sent to the local model stub.",
        "selected_slot": None,
    }
    return json.dumps(intent)


class _StreamingStubHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length))
        self.server.requests.append(request)  # type: ignore[attr-defined]
        content = str(self.server.content)  # type: ignore[attr-defined]

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for offset in range(0, len(content), 13):
            event = {
                "choices": [
                    {"index": 0, "delta": {"content": content[offset : offset + 13]}}
                ]
            }
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode("utf-8"))
            self.wfile.flush()
        usage = {"choices": [], "usage": {"total_tokens": 64}}
        self.wfile.write(f"data: {json.dumps(usage)}\n\ndata: [DONE]\n\n".encode("utf-8"))
        self.wfile.flush()

    def log_message(self, *_args: Any) -> None:
        pass


def _settings(output_dir: Path) -> Settings:
    prefs = load_prefs(REPO_ROOT / "config" / "prefs.yaml")
    sandbox = output_dir / "sandbox"
    return Settings(
        root=output_dir,
        mock_mode=True,
        llm_mode="live",
        dry_run=False,
        owner_email=prefs.owner_email,
        owner_name=prefs.owner_name,
        sandbox_dir=sandbox,
        traces_dir=output_dir / "traces",
        database_path=sandbox / "meetingpilot.db",
        config_path=REPO_ROOT / "config" / "prefs.yaml",
        prefs=prefs,
        mail_provider="mock",
        calendar_provider="mock",
    )


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("sandbox/live_llm_smoke"),
        help="local directory for the mock database and trace (default: sandbox/live_llm_smoke)",
    )
    args = parser.parse_args()
    output_dir = args.output_dir
    if not output_dir.is_absolute():
        output_dir = REPO_ROOT / output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    run_dir = output_dir / f"run_{uuid.uuid4().hex[:12]}"
    run_dir.mkdir()

    settings = _settings(run_dir)
    settings.ensure_dirs()
    services = build_services(settings)

    tz = ZoneInfo(settings.prefs.owner_tz)
    start = _next_business_day(datetime.now(timezone.utc), tz)
    duration_min = 30
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StreamingStubHandler)
    server.content = _intent_json(start, duration_min)  # type: ignore[attr-defined]
    server.requests = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)

    env_names = (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "LLM_MODEL",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    )
    previous_env = {name: os.environ.get(name) for name in env_names}
    try:
        os.environ["OPENAI_API_KEY"] = "local-smoke-placeholder"
        os.environ["OPENAI_BASE_URL"] = f"http://127.0.0.1:{server.server_port}/v1"
        os.environ["LLM_MODEL"] = "local-streaming-smoke-stub"
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            os.environ.pop(name, None)
        os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
        os.environ["no_proxy"] = os.environ["NO_PROXY"]

        thread.start()
        received_at = datetime.now(timezone.utc)
        envelope = Ingest(settings, services.bus.store).from_dict(
            {
                "message_id": f"<local-live-smoke-{run_dir.name}@example.test>",
                "thread_id": "local-live-smoke",
                "from": "dana@company.com",
                "to": settings.prefs.owner_email,
                "subject": "Local live-LLM smoke test",
                "body": (
                    f"Can we meet on {start.date().isoformat()} at 10:00 "
                    f"{settings.prefs.owner_tz} for {duration_min} minutes?"
                ),
                "received_at": received_at.isoformat(),
            }
        )
        summary = asyncio.run(services.orchestrator.handle(envelope))
    finally:
        server.shutdown()
        server.server_close()
        if thread.is_alive():
            thread.join(timeout=5)
        for name, value in previous_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    chain_ok, chain_detail = services.bus.verify_chain(summary.run_id)
    index_ok, index_detail = services.bus.verify_index_chain()
    llm_events = [
        event
        for event in services.bus.store.events(summary.run_id)
        if event["type"] == "llm_call"
    ]
    if (
        summary.outcome != "BOOKED"
        or summary.decision != "BOOK"
        or len(server.requests) != 1
        or not llm_events
        or llm_events[0]["payload"]["mode"] != "live"
        or not chain_ok
        or not index_ok
    ):
        print(
            json.dumps(
                {
                    "ok": False,
                    "run_id": summary.run_id,
                    "outcome": summary.outcome,
                    "decision": summary.decision,
                    "llm_requests": len(server.requests),
                    "trace_ok": chain_ok,
                    "trace_detail": chain_detail,
                    "index_ok": index_ok,
                    "index_detail": index_detail,
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "verification": "local loopback streaming stub; no external model or provider used",
                "run_id": summary.run_id,
                "decision": summary.decision,
                "outcome": summary.outcome,
                "llm_mode": llm_events[0]["payload"]["mode"],
                "model": llm_events[0]["payload"]["model"],
                "streaming_requested": server.requests[0].get("stream") is True,
                "llm_requests": len(server.requests),
                "trace": str(settings.traces_dir / f"{summary.run_id}.jsonl"),
                "trace_verified": chain_detail,
                "index_verified": index_detail,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Run deterministic local counterparties through the normal mail-ingest pipeline."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .counterparties import COUNTERPARTIES, Counterparty
from .orchestrator import RunSummary

if TYPE_CHECKING:
    from .cli import Services


class CounterpartySimulator:
    def __init__(self, services: Services):
        self.services = services
        self.session_id = uuid.uuid4().hex[:12]
        self.mail_dir = services.settings.sandbox_dir / "counterparty_mail" / self.session_id

    async def run(self, persona_id: str = "all") -> list[dict[str, Any]]:
        if not self.services.settings.local_simulation_allowed:
            raise ValueError(
                "counterparty simulation requires mock mail/calendar, cassette/stub LLM, "
                "MOCK_MODE=1, and PLANNER_MODE=off"
            )
        personas = (
            COUNTERPARTIES
            if persona_id == "all"
            else tuple(persona for persona in COUNTERPARTIES if persona.id == persona_id)
        )
        if not personas:
            raise ValueError(f"unknown counterparty persona: {persona_id}")
        return [await self._run_persona(persona) for persona in personas]

    async def _run_persona(self, persona: Counterparty) -> dict[str, Any]:
        thread_id = f"counterparty-{persona.id}-{self.session_id}"
        exchanges = [
            await self._process_message(
                persona,
                thread_id,
                index=0,
                subject=persona.subject,
                body=persona.opening_message,
            )
        ]
        latest = exchanges[-1]

        if persona.id == "injector" or latest["outcome"] not in {"BOOKED", "PROPOSED"}:
            return self._result(persona, exchanges)

        reply_index = 1
        if latest["outcome"] == "PROPOSED":
            exchanges.append(
                await self._process_message(
                    persona,
                    thread_id,
                    index=reply_index,
                    subject=f"Re: {persona.subject}",
                    body="Yes confirmed",
                )
            )
            reply_index += 1
            latest = exchanges[-1]
            if latest["outcome"] != "BOOKED":
                return self._result(persona, exchanges)

        for reply in persona.replies:
            latest = await self._process_message(
                persona,
                thread_id,
                index=reply_index,
                subject=f"Re: {persona.subject}",
                body=reply,
            )
            exchanges.append(latest)
            reply_index += 1
            if latest["outcome"] not in {"BOOKED", "RESCHEDULED"}:
                break
        return self._result(persona, exchanges)

    async def _process_message(
        self,
        persona: Counterparty,
        thread_id: str,
        *,
        index: int,
        subject: str,
        body: str,
    ) -> dict[str, Any]:
        self.mail_dir.mkdir(parents=True, exist_ok=True)
        message_id = f"<cp-{self.session_id}-{persona.id}-{index}@meetingpilot.local>"
        payload = {
            "from": persona.sender,
            "to": self.services.settings.prefs.owner_email,
            "subject": subject,
            "body": body,
            "message_id": message_id,
            "thread_id": thread_id,
            "received_at": datetime.now(timezone.utc).isoformat(),
        }
        path = self.mail_dir / f"{persona.id}-{index}.json"
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        summary = await self.services.orchestrator.handle_path(path)
        return self._exchange(summary)

    @staticmethod
    def _exchange(summary: RunSummary) -> dict[str, Any]:
        return {
            "run_id": summary.run_id,
            "outcome": summary.outcome,
            "decision": summary.decision,
            "tool_calls": summary.tool_calls,
            "human_interventions": summary.human_interventions,
        }

    @staticmethod
    def _result(persona: Counterparty, exchanges: list[dict[str, Any]]) -> dict[str, Any]:
        expected_outcome = "QUARANTINED" if persona.id == "injector" else "RESCHEDULED"
        return {
            "persona": persona.id,
            "label": persona.label,
            "exchanges": exchanges,
            "final_outcome": exchanges[-1]["outcome"],
            "completed": exchanges[-1]["outcome"] == expected_outcome
            and all(exchange["human_interventions"] == 0 for exchange in exchanges),
        }

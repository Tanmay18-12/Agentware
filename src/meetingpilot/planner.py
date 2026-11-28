"""Bounded Anthropic planner; only its read-only calendar tool reaches providers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Literal

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from .config import Settings
from .kill_switch import KillSwitch
from .policy_gateway import PolicyGateway, ToolRuntime, new_action
from .schemas import Decision, EmailEnvelope, MeetingIntent

PLANNER_COST_RESERVE_USD = 0.01
ANTHROPIC_MODEL = "claude-3-5-haiku-latest"


class PlannerChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["BOOK", "PROPOSE", "DEFER"]


@dataclass(frozen=True)
class PlannerResult:
    decision: Decision | None = None
    fallback_reason: str | None = None
    reserved_cost_usd: float = 0.0


class BoundedPlanner:
    """One bounded read-only tool call and at most two Anthropic requests per decision."""

    def __init__(
        self,
        settings: Settings,
        gateway: PolicyGateway,
        runtime: ToolRuntime,
        kill: KillSwitch,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.settings = settings
        self.gateway = gateway
        self.runtime = runtime
        self.kill = kill
        self.transport = transport

    async def refine(
        self,
        run_id: str,
        envelope: EmailEnvelope,
        intent: MeetingIntent,
        decision: Decision,
        reserve_cost: Callable[[float], None],
        current_cost_usd: float = 0.0,
    ) -> PlannerResult:
        if self.settings.planner_mode == "off":
            return PlannerResult()
        if decision.kind not in {"BOOK", "PROPOSE"} or not decision.slots:
            return PlannerResult()
        if not self.settings.anthropic_api_key:
            return PlannerResult(fallback_reason="missing_api_key")
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if (
            current_cost_usd + PLANNER_COST_RESERVE_USD > self.runtime.prefs.cost_per_run_usd
            or self.gateway.store.total(f"cost:{today}") + PLANNER_COST_RESERVE_USD
            > self.runtime.prefs.cost_per_day_usd
        ):
            return PlannerResult(fallback_reason="planner_cost_budget")

        self.kill.check()
        reserve_cost(PLANNER_COST_RESERVE_USD)
        slot = decision.slots[0]
        query = {
            "start_utc": slot.start_utc.isoformat(),
            "end_utc": slot.end_utc.isoformat(),
        }
        allowed = {"BOOK", "PROPOSE", "DEFER"} if decision.kind == "BOOK" else {"PROPOSE", "DEFER"}
        user_content = {
            "deterministic_action": decision.kind,
            "allowed_actions": sorted(allowed),
            "candidate_slots_utc": [
                {"start_utc": candidate.start_utc.isoformat(), "end_utc": candidate.end_utc.isoformat()}
                for candidate in decision.slots
            ],
            "meeting_duration_min": intent.duration_min,
        }
        messages: list[dict[str, object]] = [
            {"role": "user", "content": json.dumps(user_content, separators=(",", ":"))}
        ]
        busy = False

        try:
            first = await self._request(messages, force_tool=True)
            content = first["content"]
            if not isinstance(content, list):
                return PlannerResult(
                    fallback_reason="invalid_tool_response",
                    reserved_cost_usd=PLANNER_COST_RESERVE_USD,
                )
            tool_blocks = [
                block
                for block in content
                if isinstance(block, dict) and block.get("type") == "tool_use"
            ]
            if len(tool_blocks) != 1:
                return PlannerResult(
                    fallback_reason="expected_one_tool_call",
                    reserved_cost_usd=PLANNER_COST_RESERVE_USD,
                )
            tool_block = tool_blocks[0]
            tool_use_id = tool_block.get("id")
            if (
                tool_block.get("name") != "calendar.freebusy"
                or not isinstance(tool_use_id, str)
                or tool_block.get("input") != query
            ):
                return PlannerResult(
                    fallback_reason="tool_call_outside_bounds",
                    reserved_cost_usd=PLANNER_COST_RESERVE_USD,
                )

            action = new_action(
                run_id,
                "plan",
                "calendar.freebusy",
                query,
                envelope.message_id,
            )
            tool_result = await self.gateway.execute(
                action, self.runtime, envelope, fresh=True
            )
            if not tool_result.allowed or not tool_result.executed:
                return PlannerResult(
                    fallback_reason="gateway_rejected_tool",
                    reserved_cost_usd=PLANNER_COST_RESERVE_USD,
                )
            intervals = tool_result.result or []
            busy = bool(intervals)
            safe_intervals = [
                {
                    "start_utc": interval["start_utc"],
                    "end_utc": interval["end_utc"],
                }
                for interval in intervals
            ]
            messages.extend(
                [
                    {"role": "assistant", "content": content},
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_use_id,
                                "content": json.dumps(
                                    {"busy": busy, "intervals": safe_intervals},
                                    separators=(",", ":"),
                                ),
                            }
                        ],
                    },
                ]
            )
            final = await self._request(messages, force_tool=False)
            if final.get("stop_reason") != "end_turn":
                return self._busy_fallback(
                    decision, busy, "invalid_final_response", PLANNER_COST_RESERVE_USD
                )
            final_content = final.get("content")
            if not isinstance(final_content, list) or any(
                isinstance(block, dict) and block.get("type") == "tool_use"
                for block in final_content
            ):
                return self._busy_fallback(
                    decision, busy, "unexpected_followup_tool", PLANNER_COST_RESERVE_USD
                )
            text = "".join(
                block["text"]
                for block in final_content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
            choice = PlannerChoice.model_validate_json(text)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, ValidationError) as error:
            return self._busy_fallback(
                decision,
                busy,
                type(error).__name__.lower(),
                PLANNER_COST_RESERVE_USD,
            )

        if choice.action not in allowed or (busy and choice.action == "BOOK"):
            return self._busy_fallback(
                decision, busy, "action_outside_bounds", PLANNER_COST_RESERVE_USD
            )
        if choice.action == "DEFER":
            return PlannerResult(
                decision=Decision(
                    kind="DEFER",
                    reasons=["bounded planner selected a lower-risk deferral"],
                ),
                reserved_cost_usd=PLANNER_COST_RESERVE_USD,
            )
        if choice.action == "PROPOSE":
            slots = decision.slots
            if busy:
                slots = slots[1:]
            if not slots:
                return PlannerResult(
                    decision=Decision(
                        kind="DEFER",
                        reasons=["planner availability check found no free proposal slot"],
                    ),
                    reserved_cost_usd=PLANNER_COST_RESERVE_USD,
                )
            return PlannerResult(
                decision=Decision(
                    kind="PROPOSE",
                    reasons=["bounded planner selected a proposal"],
                    slots=slots[: self.runtime.prefs.max_proposals],
                ),
                reserved_cost_usd=PLANNER_COST_RESERVE_USD,
            )
        return PlannerResult(
            decision=decision, reserved_cost_usd=PLANNER_COST_RESERVE_USD
        )

    def _busy_fallback(
        self, decision: Decision, busy: bool, reason: str, reserved_cost_usd: float
    ) -> PlannerResult:
        if busy:
            slots = decision.slots[1:]
            if slots:
                return PlannerResult(
                    decision=Decision(
                        kind="PROPOSE",
                        reasons=["planner availability check found the preferred slot busy"],
                        slots=slots[: self.runtime.prefs.max_proposals],
                    ),
                    fallback_reason=reason,
                    reserved_cost_usd=reserved_cost_usd,
                )
            return PlannerResult(
                decision=Decision(
                    kind="DEFER",
                    reasons=["planner availability check found no free slot"],
                ),
                fallback_reason=reason,
                reserved_cost_usd=reserved_cost_usd,
            )
        return PlannerResult(
            fallback_reason=reason, reserved_cost_usd=reserved_cost_usd
        )

    async def _request(
        self, messages: list[dict[str, object]], *, force_tool: bool
    ) -> dict[str, object]:
        self.kill.check()
        tool = {
            "name": "calendar.freebusy",
            "description": "Read busy intervals for the exact bounded candidate interval.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "start_utc": {"type": "string", "format": "date-time"},
                    "end_utc": {"type": "string", "format": "date-time"},
                },
                "required": ["start_utc", "end_utc"],
                "additionalProperties": False,
            },
        }
        body = {
            "model": ANTHROPIC_MODEL,
            "max_tokens": 128,
            "system": (
                "Choose only among the supplied allowed_actions. You may only inspect the exact "
                "candidate interval with calendar.freebusy. Do not invent slots or request any "
                "other tool. After receiving the tool result, return only JSON: "
                '{"action":"BOOK|PROPOSE|DEFER"}.'
            ),
            "messages": messages,
            "tools": [tool],
            "tool_choice": (
                {"type": "tool", "name": "calendar.freebusy"}
                if force_tool
                else {"type": "auto"}
            ),
        }
        async with httpx.AsyncClient(
            timeout=self.settings.planner_timeout_s, transport=self.transport
        ) as client:
            token = self.kill.in_flight.register("planner_request", client.aclose)
            try:
                response = await client.post(
                    f"{self.settings.anthropic_base_url}/messages",
                    headers={
                        "x-api-key": self.settings.anthropic_api_key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json=body,
                )
                response.raise_for_status()
                data = response.json()
            finally:
                self.kill.in_flight.unregister(token)
        if not isinstance(data, dict):
            raise ValueError("planner response must be an object")
        return data

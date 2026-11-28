"""The 10-stage deterministic orchestrator. One run per email."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .adapters.base import ProviderError
from .config import Prefs, Settings
from .event_bus import EventBus
from .kill_switch import KilledError, KillSwitch
from .pipeline.composer import (
    OutputGuard,
    render_clarification,
    render_confirmation,
    render_holding_reply,
    render_proposal,
    render_reschedule_confirmation,
)
from .pipeline.ingest import DuplicateMessage, Ingest, MalformedMessage
from .pipeline.prefilter import prefilter
from .preference_memory import (
    apply_sender_duration_preference,
    extract_explicit_duration_preference,
)
from .pipeline.reader_llm import ReaderLLM, ReaderUnavailable
from .pipeline.scheduler import SlotCandidate, compute_slots
from .pipeline.screen import ScreenResult, risk_flags, screen
from .pipeline.triage import classify_action, classify_email
from .pipeline.validator import resolve_tz, validate_intent
from .planner import BoundedPlanner, PlannerResult
from .policy_gateway import AGENT_TAG, GatewayResult, PolicyGateway, ToolRuntime, new_action
from .schemas import Decision, EmailEnvelope, MeetingIntent, TimeWindow

logger = logging.getLogger(__name__)

MINUTES_SAVED = {
    "BOOKED": 7.5,
    "RESCHEDULED": 7.5,
    "PROPOSED": 4.0,
    "NEEDS_CLARIFICATION": 1.5,
    "DEFERRED": 3.0,
    "FILED": 0.5,
    "QUARANTINED": 0.0,
    "SKIPPED": 0.0,
    "HALTED": 0.0,
    "DUPLICATE": 0.0,
    "COMPENSATED": 0.0,
    "FAILED": 0.0,
}

# Identity, owner-policy and stranger risk stop automatic completion.
IMMEDIATE_DEFER_RISKS = frozenset(
    {
        "unknown_external_domain",
        "vip_sender",
        "external_attendees",
        "money_or_legal_wording",
        "too_many_attendees",
        "duration_over_policy",
    }
)
# A window the reader could not pin down is a question for the sender, not a guess.
AMBIGUITY_REASONS = frozenset(
    {"time_unresolved", "no_date_time", "invalid_time", "timezone_missing"}
)
AFFIRMATIVE_REPLY_RE = re.compile(
    r"^\s*(?:(?:yes|yeah|yep)(?:[\s,]+confirmed)?|confirmed|confirm)[\s.!]*$",
    re.IGNORECASE,
)
RESCHEDULE_REPLY_RE = re.compile(
    r"\b(?:works?\s+better|would\s+prefer|prefer\s+(?:a\s+)?different\s+time)\b",
    re.IGNORECASE,
)
EXPLICIT_CLOCK_RE = re.compile(
    r"\b(?:\d{1,2}:\d{2}|\d{1,2}\s*(?:am|pm)|noon|midnight)\b", re.IGNORECASE
)


def _as_utc_datetime(value: Any) -> datetime:
    parsed = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    )
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass
class RunSummary:
    run_id: str
    message_id: str
    outcome: str
    decision: str = "FILE"
    reasons: list[str] = field(default_factory=list)
    slots: list[dict[str, Any]] = field(default_factory=list)
    booking: dict[str, Any] | None = None
    human_interventions: int = 0
    minutes_saved: float = 0.0
    cost_usd: float = 0.0
    tool_calls: int = 0
    errors: list[str] = field(default_factory=list)
    triage_category: str = "fyi"
    triage_action: str = "pending"

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "message_id": self.message_id,
            "outcome": self.outcome,
            "decision": self.decision,
            "reasons": self.reasons,
            "slots": self.slots,
            "booking": self.booking,
            "human_interventions": self.human_interventions,
            "minutes_saved": self.minutes_saved,
            "cost_usd": self.cost_usd,
            "tool_calls": self.tool_calls,
            "errors": self.errors,
            "triage_category": self.triage_category,
            "triage_action": self.triage_action,
        }


class Orchestrator:
    def __init__(
        self,
        settings: Settings,
        bus: EventBus,
        mail: Any,
        calendar: Any,
        kill: KillSwitch,
        gateway: PolicyGateway | None = None,
        reader: ReaderLLM | None = None,
    ):
        self.settings = settings
        self.bus = bus
        self.store = bus.store
        self.prefs: Prefs = settings.prefs
        self.owner_policy = settings.owner_policy
        self.mail = mail
        self.calendar = calendar
        self.kill = kill
        self.guard = OutputGuard(self.prefs)
        self.gateway = gateway or PolicyGateway(bus, self.prefs, settings, kill)
        self.reader = reader or ReaderLLM(settings, self.prefs, kill.in_flight)
        self.runtime = ToolRuntime(
            mail=mail,
            calendar=calendar,
            guard=self.guard,
            prefs=self.prefs,
            settings=settings,
        )
        self.planner = BoundedPlanner(settings, self.gateway, self.runtime, self.kill)
        self._contexts: dict[str, dict[str, Any]] = {}
        self._tentative_holds: dict[str, set[str]] = {}
        self._run_drafts: dict[str, set[Path]] = {}

    # ==================================================================
    # public entry points
    # ==================================================================
    async def handle_path(self, path: Path) -> RunSummary:
        try:
            envelope = Ingest(self.settings, self.store).from_path(path)
        except DuplicateMessage as error:
            return self._finish_duplicate(str(error))
        except (MalformedMessage, ValueError) as error:
            return self._finish_malformed(str(error))
        return await self.handle(envelope)

    async def handle(self, envelope: EmailEnvelope) -> RunSummary:
        """Run with the kill switch able to cancel work mid-flight."""
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        self.store.start_run(run_id, envelope.message_id, _now())
        summary = RunSummary(
            run_id=run_id,
            message_id=envelope.message_id,
            outcome="FAILED",
            triage_category=classify_email(envelope),
        )
        logger.info("run started", extra={"run_id": run_id, "step_id": "init"})
        self.bus.emit(
            run_id,
            "init",
            "run_start",
            {
                "message_id": envelope.message_id,
                "from": envelope.from_addr,
                "subject": envelope.subject,
                "thread_id": envelope.thread_id,
                "llm_mode": self.settings.llm_mode,
                "mock_mode": self.settings.mock_mode,
                "human_interventions": 0,
            },
        )
        task = asyncio.create_task(
            self._run_stages_with_kill_handling(run_id, envelope, summary)
        )
        self.kill.track_task(run_id, task)
        watcher = asyncio.create_task(self.kill.watch(task))
        try:
            await task
        except Exception as error:  # fail closed: never let a stage crash the worker
            logger.error(
                "run failed closed",
                extra={
                    "run_id": run_id,
                    "step_id": "record",
                    "error_type": type(error).__name__,
                },
            )
            summary.errors.append(f"{type(error).__name__}: {error}")
            summary.outcome = "DEFERRED"
            reason = f"internal failure, failing closed ({type(error).__name__})"
            summary.reasons.append(reason)
            self._record_decision(
                run_id, summary, Decision(kind="DEFER", reasons=[reason])
            )
            deferred_item_id = f"defer_{uuid.uuid4().hex[:10]}"
            self.store.add_deferred_item(
                deferred_item_id,
                run_id,
                envelope.thread_id,
                {
                    "message_id": envelope.message_id,
                    "subject": envelope.subject,
                    "reasons": [reason],
                    "holding_reply_sent": False,
                    "draft_created": False,
                },
            )
            self.bus.emit(
                run_id,
                "record",
                "deferred_item_added",
                {"deferred_item_id": deferred_item_id, "reasons": [reason]},
            )
            self.bus.emit(
                run_id,
                "record",
                "run_error",
                {"error": type(error).__name__, "detail": str(error)[:400]},
            )
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            self.kill.untrack_task(run_id, task)
            thread = self.store.get_thread_state(envelope.thread_id)
            if (
                thread
                and thread["status"] == "awaiting_sender"
                and thread["payload"].get("sender", "").strip().lower()
                == envelope.from_addr.strip().lower()
                and thread["payload"].get("message_id") != envelope.message_id
            ):
                payload = dict(thread["payload"])
                payload["closed_after_reply"] = envelope.message_id
                self.store.set_thread_state(
                    envelope.thread_id, run_id, "closed", payload
                )
            self._finalize(summary)
        return summary

    async def _run_stages_with_kill_handling(
        self, run_id: str, envelope: EmailEnvelope, summary: RunSummary
    ) -> None:
        try:
            await self._run_stages(run_id, envelope, summary)
        except asyncio.CancelledError:
            if not self.kill.is_triggered():
                raise
            await self._finish_killed_run(
                run_id, envelope, summary, "kill switch cancelled the run"
            )
        except KilledError as error:
            await self._finish_killed_run(run_id, envelope, summary, str(error))

    async def _finish_killed_run(
        self, run_id: str, envelope: EmailEnvelope, summary: RunSummary, detail: str
    ) -> None:
        summary.outcome = "HALTED"
        summary.decision = "DEFER"
        summary.reasons.append(detail)
        self.bus.emit(
            run_id,
            "kill",
            "kill",
            {
                "state": "HALTED",
                "triggered_at": self.kill.triggered_at,
                "triggered_by": self.kill.triggered_by,
                "reason": self.kill.reason,
                "snapshot": {"outcome": summary.outcome, "detail": detail},
            },
        )
        await self._cleanup_killed_run(run_id, envelope)
        self.kill.complete_halt()
        self.bus.emit(run_id, "kill", "KILLED", self.kill.report())

    # ==================================================================
    # stages
    # ==================================================================
    async def _run_stages(self, run_id: str, envelope: EmailEnvelope, summary: RunSummary) -> None:
        self._enter(run_id, 1, "ingest")
        self.bus.emit(
            run_id,
            "ingest",
            "ingested",
            {
                "message_id": envelope.message_id,
                "bytes": envelope.size_bytes,
                "hidden_text": envelope.hidden_text_flag,
                "header_flags": envelope.header_flags,
            },
            parent_id="1_ingest",
        )
        self._leave(run_id, 1, "ingest")

        # ---- 2 prefilter ---------------------------------------------
        self._enter(run_id, 2, "prefilter")
        self.kill.check()
        pre = prefilter(envelope, self.prefs, self.store)
        if pre.skip:
            screening = screen(envelope)
            if screening.quarantine or screening.spoof:
                self._leave(run_id, 2, "prefilter", "suspicious_override")
                self._enter(run_id, 3, "screen")
                self.bus.emit(
                    run_id,
                    "screen",
                    "screened",
                    {
                        "injection_score": screening.injection_score,
                        "flags": list(screening.flags),
                        "spoof": screening.spoof,
                    },
                )
                summary.triage_category = classify_email(
                    envelope, screening=screening, prefilter_reason=pre.reason
                )
                summary.outcome = "QUARANTINED"
                summary.decision = "QUARANTINE"
                summary.reasons.extend(screening.flags or ["suspicious message"])
                self._record_decision(
                    run_id, summary, Decision(kind="QUARANTINE", reasons=summary.reasons)
                )
                await self._quarantine(run_id, envelope, summary)
                self._leave(run_id, 3, "screen", "quarantined")
                return
            summary.triage_category = classify_email(
                envelope, prefilter_reason=pre.reason
            )
            self.bus.emit(run_id, "prefilter", "skipped", {"reason": pre.reason})
            summary.outcome = "SKIPPED"
            summary.decision = "FILE"
            summary.reasons.append(pre.reason)
            self._leave(run_id, 2, "prefilter", "skipped")
            return
        self._leave(run_id, 2, "prefilter")

        # ---- 3 screen ------------------------------------------------
        self._enter(run_id, 3, "screen")
        self.kill.check()
        screening = screen(envelope)
        self.bus.emit(
            run_id,
            "screen",
            "screened",
            {
                "injection_score": screening.injection_score,
                "flags": list(screening.flags),
                "spoof": screening.spoof,
            },
        )
        if screening.quarantine or screening.spoof:
            summary.triage_category = classify_email(envelope, screening=screening)
            summary.outcome = "QUARANTINED"
            summary.decision = "QUARANTINE"
            summary.reasons.extend(screening.flags or ["injection score above threshold"])
            self._record_decision(run_id, summary, Decision(kind="QUARANTINE", reasons=summary.reasons))
            await self._quarantine(run_id, envelope, summary)
            self._leave(run_id, 3, "screen", "quarantined")
            return
        self._leave(run_id, 3, "screen")

        thread = self.store.get_thread_state(envelope.thread_id)
        thread_sender_matches = bool(
            thread
            and thread["payload"].get("sender", "").strip().lower()
            == envelope.from_addr.strip().lower()
        )
        if thread_sender_matches:
            cancelled_jobs = self.store.cancel_thread_jobs(
                envelope.thread_id, kinds=("sender_nudge",)
            )
            if cancelled_jobs:
                self.bus.emit(
                    run_id,
                    "ingest",
                    "scheduled_jobs_cancelled",
                    {"count": cancelled_jobs, "reason": "new message arrived in thread"},
                )

        # ---- 4 reader LLM (zero tools) -------------------------------
        self._enter(run_id, 4, "reader_llm")
        self.kill.check()
        try:
            reading = await self.reader.read(envelope)
        except (ReaderUnavailable, ProviderError) as error:
            summary.errors.append(f"reader: {error}")
            summary.reasons.append("reader LLM unavailable; failing closed")
            self.bus.emit(run_id, "reader_llm", "reader_failed", {"error": str(error)})
            await self._defer(
                run_id,
                envelope,
                summary,
                ["reader unavailable"],
            )
            self._leave(run_id, 4, "reader_llm", "failed")
            return
        summary.cost_usd += reading.cost_usd
        self.store.bump_total(f"cost:{datetime.now(timezone.utc).strftime('%Y-%m-%d')}", reading.cost_usd)
        self.store.finish_run(run_id, cost_usd=self.store.total(f"cost:{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"))
        self.bus.emit(
            run_id,
            "reader_llm",
            "llm_call",
            {
                "mode": reading.mode,
                "model": reading.model,
                "tokens": reading.tokens,
                "cost_usd": reading.cost_usd,
                "tools": [],
                "cassette_hit": reading.cassette_hit,
                "intent": reading.intent.model_dump(mode="json"),
            },
            cost_usd=reading.cost_usd,
        )
        resume_state = thread if thread_sender_matches else None
        intent = self._resume_thread_intent(envelope, reading.intent, resume_state)
        sender = envelope.from_addr.strip().lower()
        sender_parts = sender.rsplit("@", 1)
        sender_domain = sender_parts[-1] if len(sender_parts) == 2 else ""
        memory_eligible = bool(
            sender_domain
            and self.prefs.domain_allowed(sender_domain)
            and sender_domain in self.owner_policy.booking_domains(self.prefs)
        )
        duration_limit = self.owner_policy.max_duration_min
        if memory_eligible:
            intent, memory_applied = apply_sender_duration_preference(
                intent,
                envelope.body_text,
                self.store.get_sender_preference(sender),
                self.prefs.allowed_durations,
                duration_limit,
            )
            if memory_applied:
                self.bus.emit(
                    run_id,
                    "reader_llm",
                    "sender_preference_applied",
                    {"duration_min": intent.duration_min, "source": "explicit_prior_preference"},
                )
            if intent.kind == "meeting_request" and not intent.injection_suspected:
                learned_duration = extract_explicit_duration_preference(
                    envelope.body_text,
                    self.prefs.allowed_durations,
                    duration_limit,
                )
                if learned_duration is not None:
                    self.store.set_sender_preference(sender, learned_duration)
                    self.bus.emit(
                        run_id,
                        "reader_llm",
                        "sender_preference_learned",
                        {"duration_min": learned_duration, "source": "explicit_sender_statement"},
                    )
        summary.triage_category = classify_email(
            envelope, intent=intent, screening=screening
        )
        self._leave(run_id, 4, "reader_llm")

        # ---- 5 validate ----------------------------------------------
        self._enter(run_id, 5, "validate")
        self.kill.check()
        validation = validate_intent(intent, self.prefs, envelope.received_at)
        self.bus.emit(
            run_id,
            "validate",
            "validated",
            {"ok": validation.ok, "issues": validation.issues, "duration_min": validation.duration_min},
        )
        if validation.hard_fail:
            summary.outcome = "NEEDS_CLARIFICATION"
            summary.decision = "CLARIFY"
            summary.reasons.extend(validation.issues)
            await self._clarify(run_id, envelope, intent, summary, validation.issues[0] if validation.issues else None)
            self._leave(run_id, 5, "validate", "invalid")
            return
        self._leave(run_id, 5, "validate")

        # ---- 6 schedule ----------------------------------------------
        self._enter(run_id, 6, "schedule")
        self.kill.check()
        busy = await self._read_busy(run_id, envelope)
        if busy is None:
            summary.outcome = "DEFERRED"
            summary.decision = "DEFER"
            summary.reasons.append("calendar free/busy unavailable")
            await self._defer(run_id, envelope, summary, ["calendar unavailable"])
            self._leave(run_id, 6, "schedule", "failed")
            return
        resolution_issues: list[str] = []
        slots = compute_slots(
            intent, self.prefs, busy, envelope.received_at, issues=resolution_issues
        )
        ambiguous = [issue for issue in resolution_issues if "ambiguous" in issue]
        if ambiguous:
            # Never guess which side of a fall-back hour the requester meant.
            summary.outcome = "NEEDS_CLARIFICATION"
            summary.decision = "CLARIFY"
            summary.reasons.extend(ambiguous)
            self.bus.emit(run_id, "schedule", "ambiguous_time", {"issues": ambiguous})
            await self._clarify(
                run_id,
                envelope,
                intent,
                summary,
                "That time occurs twice because the clocks change. Which one did you mean? "
                "Please reply with the time including an explicit UTC offset (e.g. 09:00+05:30).",
            )
            self._leave(run_id, 6, "schedule", "ambiguous")
            return
        self._contexts[run_id] = {
            "envelope": envelope.model_dump(mode="json"),
            "intent": intent.model_dump(mode="json"),
            "busy": [dict(item) for item in busy],
            "screen": {
                "injection_score": screening.injection_score,
                "flags": list(screening.flags),
                "spoof": screening.spoof,
            },
            "slots": [slot.model_dump(mode="json") for slot in slots],
        }
        self.bus.emit(
            run_id,
            "schedule",
            "scheduled",
            {"busy_intervals": len(busy), "candidates": [s.model_dump(mode="json") for s in slots]},
        )
        self._leave(run_id, 6, "schedule")

        # ---- 7 decide ------------------------------------------------
        self._enter(run_id, 7, "decide")
        decision = self._decide(envelope, intent, slots, screening)

        def reserve_planner_cost(amount_usd: float) -> None:
            summary.cost_usd += amount_usd
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            self.store.bump_total(f"cost:{today}", amount_usd)

        current_thread = self.store.get_thread_state(envelope.thread_id)
        if current_thread and current_thread["status"] in {
            "awaiting_sender",
            "confirmed",
            "rescheduling",
        }:
            planner_result = PlannerResult()
            self.bus.emit(
                run_id,
                "decide",
                "planner_skipped",
                {"reason": "thread continuation uses persisted deterministic state"},
            )
        else:
            planner_result = await self.planner.refine(
                run_id,
                envelope,
                intent,
                decision,
                reserve_cost=reserve_planner_cost,
                current_cost_usd=summary.cost_usd,
            )
        if planner_result.fallback_reason:
            logger.warning(
                "bounded planner fell back to the fixed decision",
                extra={
                    "run_id": run_id,
                    "step_id": "7_decide",
                    "fallback_reason": planner_result.fallback_reason,
                },
            )
            self.bus.emit(
                run_id,
                "decide",
                "planner_fallback",
                {
                    "reason": planner_result.fallback_reason,
                    "reserved_cost_usd": planner_result.reserved_cost_usd,
                },
            )
        if planner_result.decision is not None:
            decision = planner_result.decision
            self.bus.emit(
                run_id,
                "decide",
                "planner_decision",
                {
                    "kind": decision.kind,
                    "reasons": decision.reasons,
                    "reserved_cost_usd": planner_result.reserved_cost_usd,
                },
            )
        self._record_decision(run_id, summary, decision)
        summary.slots = [slot.model_dump(mode="json") for slot in decision.slots]
        self._leave(run_id, 7, "decide", decision.kind.lower())

        # ---- 8 act ---------------------------------------------------
        self._enter(run_id, 8, "act")
        self.kill.check()
        if decision.kind == "BOOK":
            await self._act_book(run_id, envelope, intent, decision, summary)
        elif decision.kind == "PROPOSE":
            await self._act_propose(run_id, envelope, intent, decision, summary)
        elif decision.kind == "CLARIFY":
            summary.outcome = "NEEDS_CLARIFICATION"
            await self._clarify(run_id, envelope, intent, summary, None)
        elif decision.kind == "DEFER":
            await self._defer(run_id, envelope, summary, decision.reasons)
        elif decision.kind == "FILE":
            await self._act_file(run_id, envelope, summary)
        self._leave(run_id, 8, "act", summary.outcome.lower())

        # ---- 9 verify ------------------------------------------------
        if decision.kind == "BOOK" and summary.booking:
            self._enter(run_id, 9, "verify")
            if intent.kind == "reschedule":
                self.bus.emit(
                    run_id,
                    "verify",
                    "reschedule_verified",
                    {
                        "event_id": summary.booking["event_id"],
                        "start_utc": summary.booking["start_utc"],
                    },
                )
            else:
                await self._verify_booking(run_id, envelope, summary)
            self._leave(run_id, 9, "verify", summary.outcome.lower())

    # ==================================================================
    # decisions
    # ==================================================================
    def _decide(
        self,
        envelope: EmailEnvelope,
        intent: MeetingIntent,
        slots: list[SlotCandidate],
        screening: ScreenResult,
    ) -> Decision:
        if screening.spoof:
            return Decision(kind="QUARANTINE", reasons=["header identity mismatch"])

        if intent.injection_suspected or screening.injection_score >= 0.5:
            return Decision(kind="QUARANTINE", reasons=["injection suspected"])

        thread = self.store.get_thread_state(envelope.thread_id)
        if thread and (
            not thread["payload"].get("sender")
            or thread["payload"]["sender"].strip().lower()
            != envelope.from_addr.strip().lower()
        ):
            return Decision(kind="FILE", reasons=["sender does not match the stored thread participant"])

        if thread and thread["status"] == "rescheduling":
            return Decision(
                kind="DEFER",
                reasons=["previous reschedule could not be verified; owner review is required"],
            )

        if intent.kind == "not_meeting":
            return Decision(kind="FILE", reasons=["not a meeting request"])

        if intent.kind == "other":
            if classify_email(envelope, intent=intent) == "question":
                return Decision(
                    kind="DEFER",
                    reasons=["non-meeting question requires owner response"],
                )
            return Decision(kind="FILE", reasons=["informational non-meeting email"])

        if intent.kind == "cancel":
            return Decision(
                kind="DEFER",
                reasons=["cancellation requested: the agent cannot safely edit existing events"],
            )

        if intent.kind == "reschedule" and not (
            thread and thread["status"] == "confirmed"
        ):
            return Decision(kind="DEFER", reasons=["reschedule target is not a known agent-owned event"])

        if intent.kind == "slot_selection":
            if thread and thread["status"] == "awaiting_sender":
                chosen = intent.selected_slot
                pending = thread["payload"].get("slots", [])
                if chosen is not None and 0 <= chosen < len(pending):
                    slot = SlotCandidate.model_validate(pending[chosen])
                    return Decision(
                        kind="BOOK",
                        reasons=[f"thread owner picked option {chosen + 1}"],
                        slots=[slot],
                    )
                return Decision(kind="CLARIFY", reasons=["selected option not understood"])
            return Decision(kind="CLARIFY", reasons=["slot selection without a pending proposal"])

        if thread and thread["status"] == "awaiting_sender" and intent.kind == "meeting_request":
            # A reply in a pending thread that is not a selection stays in that negotiation.
            return Decision(
                kind="PROPOSE",
                reasons=["thread is awaiting a sender response"],
                slots=slots[: self.prefs.max_proposals],
            )

        risks = risk_flags(envelope, intent, self.prefs, self.owner_policy)
        blocking = [risk for risk in risks if risk in IMMEDIATE_DEFER_RISKS]
        if blocking:
            return Decision(kind="DEFER", reasons=blocking, slots=slots[:1])

        if not intent.windows or AMBIGUITY_REASONS & set(intent.ambiguity):
            return Decision(
                kind="CLARIFY", reasons=intent.ambiguity or ["no time window in the request"]
            )

        soft = [risk for risk in risks if risk not in IMMEDIATE_DEFER_RISKS]
        if soft:
            return Decision(kind="DEFER", reasons=soft, slots=slots[:1])

        if not self.owner_policy.auto_booking_enabled:
            if slots:
                return Decision(
                    kind="PROPOSE",
                    reasons=["automatic booking is disabled by owner policy"],
                    slots=slots[: self.prefs.max_proposals],
                )
            return Decision(
                kind="DEFER",
                reasons=["automatic booking is disabled and no proposal slot is available"],
            )

        if not slots:
            return Decision(kind="DEFER", reasons=["no conflict-free slot inside the policy"])

        if intent.kind == "reschedule":
            exact = self._exact_requested_start(intent)
            if exact is None or slots[0].start_utc != exact:
                return Decision(
                    kind="DEFER",
                    reasons=["requested reschedule time is unavailable; existing event was not changed"],
                )
            return Decision(
                kind="BOOK",
                reasons=["reschedule the agent-owned event to the requested slot"],
                slots=[slots[0]],
            )

        exact = self._exact_requested_start(intent)
        if exact is not None:
            if slots[0].start_utc == exact:
                return Decision(kind="BOOK", reasons=["requested slot is free"], slots=[slots[0]])
            return Decision(
                kind="PROPOSE",
                reasons=["requested slot is unavailable"],
                slots=slots[: self.prefs.max_proposals],
            )

        return Decision(kind="BOOK", reasons=["conflict-free slot found"], slots=[slots[0]])

    def _resume_thread_intent(
        self,
        envelope: EmailEnvelope,
        intent: MeetingIntent,
        thread: dict[str, Any] | None,
    ) -> MeetingIntent:
        if not thread:
            return intent
        payload = thread["payload"]
        if (
            thread["status"] == "awaiting_sender"
            and payload.get("slots")
            and AFFIRMATIVE_REPLY_RE.fullmatch(envelope.body_text)
        ):
            return intent.model_copy(
                update={
                    "kind": "slot_selection",
                    "selected_slot": 0,
                    "title": payload.get("event_title") or intent.title,
                    "duration_min": payload.get("duration_min", intent.duration_min),
                    "windows": [],
                    "ambiguity": [],
                }
            )

        if (
            thread["status"] == "confirmed"
            and AFFIRMATIVE_REPLY_RE.fullmatch(envelope.body_text)
        ):
            return intent.model_copy(
                update={"kind": "not_meeting", "windows": [], "ambiguity": []}
            )

        is_reschedule = intent.kind == "reschedule" or bool(
            RESCHEDULE_REPLY_RE.search(envelope.body_text)
        )
        if intent.kind == "meeting_request" and intent.windows:
            is_reschedule = True
        if thread["status"] != "confirmed" or not is_reschedule:
            return intent

        start_raw = payload.get("start_utc")
        end_raw = payload.get("end_utc")
        if not start_raw or not end_raw:
            return intent
        old_start = _as_utc_datetime(start_raw)
        old_end = _as_utc_datetime(end_raw)
        duration_min = max(1, int((old_end - old_start).total_seconds() // 60))
        windows = intent.windows
        if (
            windows
            and windows[0].start_iso
            and not EXPLICIT_CLOCK_RE.search(windows[0].raw_phrase)
        ):
            window = windows[0]
            tz = resolve_tz(window.tz, self.prefs.owner_tz)
            requested_start = _as_utc_datetime(window.start_iso).astimezone(tz)
            existing_start = old_start.astimezone(tz)
            start = datetime.combine(
                requested_start.date(), existing_start.timetz().replace(tzinfo=None), tzinfo=tz
            )
            end = start.astimezone(timezone.utc) + timedelta(minutes=duration_min)
            windows = [
                window.model_copy(
                    update={
                        "start_iso": start.isoformat(),
                        "end_iso": end.isoformat(),
                        "flexibility": "exact",
                    }
                )
            ]
        return intent.model_copy(
            update={
                "kind": "reschedule",
                "title": payload.get("title") or intent.title,
                "duration_min": duration_min,
                "windows": windows,
                "ambiguity": [
                    item
                    for item in intent.ambiguity
                    if item not in {"timezone_missing", "no_date_time"}
                ],
            }
        )

    def _exact_requested_start(self, intent: MeetingIntent) -> datetime | None:
        for window in intent.windows:
            if window.flexibility == "exact" and window.start_iso:
                try:
                    return datetime.fromisoformat(window.start_iso.replace("Z", "+00:00")).astimezone(
                        timezone.utc
                    )
                except ValueError:
                    return None
        return None

    # ==================================================================
    # actions
    # ==================================================================
    async def _act_book(
        self,
        run_id: str,
        envelope: EmailEnvelope,
        intent: MeetingIntent,
        decision: Decision,
        summary: RunSummary,
    ) -> None:
        candidates = list(decision.slots)
        if intent.kind == "reschedule":
            await self._act_reschedule(run_id, envelope, intent, candidates, summary)
            return

        for attempt, slot in enumerate(candidates[:3]):
            hold = await self._act(
                run_id,
                "act",
                "calendar.create_hold",
                {
                    "title": intent.title,
                    "start_utc": slot.start_utc.isoformat(),
                    "end_utc": slot.end_utc.isoformat(),
                    "attendees": [envelope.from_addr],
                    "agent_tag": AGENT_TAG,
                },
                envelope,
            )
            if not hold.allowed:
                continue
            event_id = (hold.result or {}).get("event_id")
            if not event_id:
                continue

            # Two-phase commit: re-check free/busy immediately before confirming.
            recheck = await self._act(
                run_id,
                "verify",
                "calendar.freebusy",
                {"start_utc": slot.start_utc.isoformat(), "end_utc": slot.end_utc.isoformat()},
                envelope,
                fresh=True,
            )
            conflict = False
            if recheck.allowed:
                for interval in recheck.result or []:
                    if interval.get("event_id") == event_id:
                        continue
                    if interval["start_utc"] < slot.end_utc.isoformat() and interval[
                        "end_utc"
                    ] > slot.start_utc.isoformat():
                        conflict = True
                        break
            if conflict:
                await self._act(
                    run_id,
                    "verify",
                    "calendar.cancel_own_hold",
                    {"event_id": event_id},
                    envelope,
                )
                self.bus.emit(
                    run_id, "act", "race_detected", {"event_id": event_id, "attempt": attempt + 1}
                )
                continue

            confirm = await self._act(
                run_id,
                "act",
                "calendar.confirm_event",
                {
                    "event_id": event_id,
                    "start_utc": slot.start_utc.isoformat(),
                    "end_utc": slot.end_utc.isoformat(),
                    "attendees": [envelope.from_addr],
                    "agent_tag": AGENT_TAG,
                },
                envelope,
            )
            if not confirm.allowed:
                await self._act(
                    run_id, "verify", "calendar.cancel_own_hold", {"event_id": event_id}, envelope
                )
                await self._gate_downgrade(
                    run_id, envelope, summary, confirm
                )
                return

            meeting_url = f"{self.prefs.meeting_url_prefix.rstrip('/')}/{run_id}"
            subject, body = render_confirmation(intent, slot, self.prefs, meeting_url)
            summary.booking = {
                "event_id": event_id,
                "start_utc": slot.start_utc.isoformat(),
                "end_utc": slot.end_utc.isoformat(),
                "title": intent.title,
                "meeting_url": meeting_url,
            }
            thread_payload = {
                "slots": [slot.model_dump(mode="json")],
                "event_id": event_id,
                "sender": envelope.from_addr,
                "message_id": envelope.message_id,
                "subject": envelope.subject,
                "title": intent.title,
                "duration_min": intent.duration_min,
                "meeting_url": meeting_url,
                "start_utc": slot.start_utc.isoformat(),
                "end_utc": slot.end_utc.isoformat(),
            }
            self.store.set_thread_state(
                envelope.thread_id,
                run_id,
                "confirmed",
                thread_payload,
            )
            self._schedule_meeting_followups(
                run_id, envelope, event_id, intent.title, slot
            )
            sent = await self._send(run_id, envelope, summary, intent, subject, body, [slot])
            if sent is None:
                return
            await self._label(run_id, envelope, "meeting-booked")
            summary.outcome = "BOOKED"
            return

        summary.reasons.append("no hold could be confirmed after re-checks")
        await self._defer(run_id, envelope, summary, summary.reasons)

    async def _act_reschedule(
        self,
        run_id: str,
        envelope: EmailEnvelope,
        intent: MeetingIntent,
        candidates: list[SlotCandidate],
        summary: RunSummary,
    ) -> None:
        thread = self.store.get_thread_state(envelope.thread_id)
        if (
            not thread
            or thread["status"] != "confirmed"
            or not candidates
            or not thread["payload"].get("event_id")
        ):
            await self._defer(
                run_id,
                envelope,
                summary,
                ["reschedule requires a confirmed MeetingPilot event"],
                send_holding_reply=False,
            )
            return

        payload = dict(thread["payload"])
        if payload.get("sender", "").strip().lower() != envelope.from_addr.strip().lower():
            await self._defer(
                run_id,
                envelope,
                summary,
                ["sender does not match the confirmed thread participant"],
                send_holding_reply=False,
            )
            return

        event_id = str(payload["event_id"])
        event_result = await self._act(
            run_id, "act", "calendar.get_own_event", {"event_id": event_id}, envelope, fresh=True
        )
        event = event_result.result if event_result.allowed and event_result.executed else None
        if (
            not event
            or event.get("status") != "confirmed"
            or event.get("agent_tag") != AGENT_TAG
        ):
            await self._defer(
                run_id,
                envelope,
                summary,
                ["reschedule target is not a confirmed MeetingPilot-owned event"],
                send_holding_reply=False,
            )
            return

        old_start = _as_utc_datetime(event["start_utc"])
        old_end = _as_utc_datetime(event["end_utc"])
        attendees = list(event.get("attendees") or [])
        slot = candidates[0]
        if (
            intent.windows
            and intent.windows[0].start_iso
            and not EXPLICIT_CLOCK_RE.search(intent.windows[0].raw_phrase)
        ):
            tz = resolve_tz(intent.windows[0].tz, self.prefs.owner_tz)
            target_date = slot.start_utc.astimezone(tz).date()
            current_local_start = old_start.astimezone(tz)
            adjusted_start = datetime.combine(
                target_date,
                current_local_start.timetz().replace(tzinfo=None),
                tzinfo=tz,
            )
            duration = old_end - old_start
            adjusted_start_utc = adjusted_start.astimezone(timezone.utc)
            slot = SlotCandidate(
                start_utc=adjusted_start_utc,
                end_utc=adjusted_start_utc + duration,
                score=slot.score,
                reasons=slot.reasons,
            )
        rescheduling_payload = {
            **payload,
            "previous_start_utc": old_start.isoformat(),
            "previous_end_utc": old_end.isoformat(),
            "pending_start_utc": slot.start_utc.isoformat(),
        }
        self.store.set_thread_state(
            envelope.thread_id, run_id, "rescheduling", rescheduling_payload
        )
        changed = await self._act(
            run_id,
            "act",
            "calendar.confirm_event",
            {
                "event_id": event_id,
                "start_utc": slot.start_utc.isoformat(),
                "end_utc": slot.end_utc.isoformat(),
                "attendees": attendees,
                "agent_tag": AGENT_TAG,
            },
            envelope,
        )
        if not changed.allowed or not changed.executed:
            await self._defer(
                run_id,
                envelope,
                summary,
                [f"reschedule was not applied: {changed.decision.explanation}"],
                send_holding_reply=False,
            )
            self.store.set_thread_state(envelope.thread_id, run_id, "confirmed", payload)
            return

        read_back = await self._act(
            run_id, "act", "calendar.get_own_event", {"event_id": event_id}, envelope, fresh=True
        )
        busy = await self._act(
            run_id,
            "act",
            "calendar.freebusy",
            {"start_utc": slot.start_utc.isoformat(), "end_utc": slot.end_utc.isoformat()},
            envelope,
            fresh=True,
        )
        moved = read_back.result if read_back.allowed and read_back.executed else None
        problems: list[str] = []
        if not moved or moved.get("status") != "confirmed":
            problems.append("rescheduled event could not be read back as confirmed")
        elif (
            moved.get("agent_tag") != AGENT_TAG
            or _as_utc_datetime(moved["start_utc"]) != slot.start_utc.astimezone(timezone.utc)
            or _as_utc_datetime(moved["end_utc"]) != slot.end_utc.astimezone(timezone.utc)
        ):
            problems.append("rescheduled event does not match the requested slot")
        if not busy.allowed or not busy.executed:
            problems.append("rescheduled slot could not be checked for conflicts")
        elif any(
            interval.get("event_id") != event_id
            and _as_utc_datetime(interval["start_utc"]) < slot.end_utc
            and _as_utc_datetime(interval["end_utc"]) > slot.start_utc
            for interval in busy.result or []
        ):
            problems.append("overlap detected after rescheduling")

        if problems:
            rollback = await self._act(
                run_id,
                "act",
                "calendar.confirm_event",
                {
                    "event_id": event_id,
                    "start_utc": old_start.isoformat(),
                    "end_utc": old_end.isoformat(),
                    "attendees": attendees,
                    "agent_tag": AGENT_TAG,
                },
                envelope,
            )
            restored = False
            if rollback.allowed and rollback.executed:
                rollback_read = await self._act(
                    run_id,
                    "act",
                    "calendar.get_own_event",
                    {"event_id": event_id},
                    envelope,
                    fresh=True,
                )
                restored_event = (
                    rollback_read.result
                    if rollback_read.allowed and rollback_read.executed
                    else None
                )
                restored = bool(
                    restored_event
                    and restored_event.get("status") == "confirmed"
                    and restored_event.get("agent_tag") == AGENT_TAG
                    and _as_utc_datetime(restored_event["start_utc"]) == old_start
                    and _as_utc_datetime(restored_event["end_utc"]) == old_end
                )
            await self._defer(
                run_id,
                envelope,
                summary,
                problems + ([] if restored else ["original event restoration is unverified"]),
                send_holding_reply=False,
            )
            self.store.set_thread_state(
                envelope.thread_id,
                run_id,
                "confirmed" if restored else "rescheduling",
                payload if restored else rescheduling_payload,
            )
            self.bus.emit(
                run_id,
                "verify",
                "reschedule_verification_failed",
                {"event_id": event_id, "problems": problems, "restored": restored},
            )
            return

        new_payload = {
            **payload,
            "message_id": envelope.message_id,
            "subject": envelope.subject,
            "title": event.get("title") or payload.get("title") or intent.title,
            "duration_min": int((slot.end_utc - slot.start_utc).total_seconds() // 60),
            "start_utc": slot.start_utc.isoformat(),
            "end_utc": slot.end_utc.isoformat(),
            "slots": [slot.model_dump(mode="json")],
        }
        self.store.cancel_thread_jobs(
            envelope.thread_id, kinds=("meeting_reminder", "meeting_wrapup")
        )
        self.store.set_thread_state(envelope.thread_id, run_id, "confirmed", new_payload)
        self._schedule_meeting_followups(
            run_id, envelope, event_id, new_payload["title"], slot
        )

        meeting_url = payload.get("meeting_url") or (
            f"{self.prefs.meeting_url_prefix.rstrip('/')}/{thread['run_id'] or run_id}"
        )
        summary.booking = {
            "event_id": event_id,
            "start_utc": slot.start_utc.isoformat(),
            "end_utc": slot.end_utc.isoformat(),
            "title": new_payload["title"],
            "meeting_url": meeting_url,
        }
        subject, body = render_reschedule_confirmation(intent, slot, self.prefs, meeting_url)
        sent = await self._send(run_id, envelope, summary, intent, subject, body, [slot])
        if sent is None:
            self.store.set_thread_state(envelope.thread_id, run_id, "confirmed", new_payload)
            return
        await self._label(run_id, envelope, "meeting-rescheduled")
        summary.outcome = "RESCHEDULED"

    def _schedule_meeting_followups(
        self,
        run_id: str,
        envelope: EmailEnvelope,
        event_id: str,
        title: str,
        slot: SlotCandidate,
    ) -> None:
        now = datetime.now(timezone.utc)
        reminder_at = max(now, slot.start_utc - timedelta(hours=24))
        self.store.schedule_job(
            f"meeting-reminder:{run_id}",
            "meeting_reminder",
            reminder_at.isoformat(),
            {
                "thread_id": envelope.thread_id,
                "to": envelope.from_addr,
                "message_id": envelope.message_id,
                "subject": envelope.subject,
                "event_id": event_id,
            },
        )
        self.store.schedule_job(
            f"meeting-wrapup:{run_id}",
            "meeting_wrapup",
            slot.end_utc.astimezone(timezone.utc).isoformat(),
            {
                "thread_id": envelope.thread_id,
                "event_id": event_id,
                "title": title,
                "end_utc": slot.end_utc.isoformat(),
            },
        )

    async def _act_propose(
        self,
        run_id: str,
        envelope: EmailEnvelope,
        intent: MeetingIntent,
        decision: Decision,
        summary: RunSummary,
    ) -> None:
        slots = decision.slots[: self.prefs.max_proposals]
        subject, body = render_proposal(intent, slots, self.prefs)
        sent = await self._send(run_id, envelope, summary, intent, subject, body, slots)
        if sent is None:
            return
        thread_payload = {
            "slots": [slot.model_dump(mode="json") for slot in slots],
            "event_title": intent.title,
            "duration_min": intent.duration_min,
            "sender": envelope.from_addr,
            "message_id": envelope.message_id,
            "subject": envelope.subject,
        }
        self.store.set_thread_state(
            envelope.thread_id, run_id, "awaiting_sender", thread_payload
        )
        self._schedule_sender_nudge(run_id, envelope)
        await self._label(run_id, envelope, "meeting-proposed")
        summary.outcome = "PROPOSED"

    async def _clarify(
        self,
        run_id: str,
        envelope: EmailEnvelope,
        intent: MeetingIntent,
        summary: RunSummary,
        question: str | None,
    ) -> None:
        subject, body = render_clarification(intent, self.prefs, question)
        sent = await self._send(run_id, envelope, summary, intent, subject, body, [])
        if sent is None:
            return
        summary.outcome = "NEEDS_CLARIFICATION"
        summary.decision = "CLARIFY"
        previous = self.store.get_thread_state(envelope.thread_id)
        payload = {
            "question": question or "time/duration",
            "sender": envelope.from_addr,
            "message_id": envelope.message_id,
            "subject": envelope.subject,
        }
        if previous and previous["status"] == "confirmed":
            payload = {**previous["payload"], "pending_question": payload["question"]}
            status = "confirmed"
        else:
            status = "awaiting_sender"
        self.store.set_thread_state(
            envelope.thread_id,
            run_id,
            status,
            payload,
        )
        if status == "awaiting_sender":
            self._schedule_sender_nudge(run_id, envelope)

    async def _act_file(self, run_id: str, envelope: EmailEnvelope, summary: RunSummary) -> None:
        await self._label(run_id, envelope, "not-a-meeting")
        self.bus.emit(run_id, "act", "digest_entry", {"subject": envelope.subject, "from": envelope.from_addr})
        summary.outcome = "FILED"
        summary.decision = "FILE"

    def _schedule_sender_nudge(self, run_id: str, envelope: EmailEnvelope) -> None:
        received_at = envelope.received_at
        if received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=timezone.utc)
        due_at = max(
            datetime.now(timezone.utc),
            received_at.astimezone(timezone.utc) + timedelta(hours=24),
        )
        self.store.schedule_job(
            f"sender-nudge:{run_id}",
            "sender_nudge",
            due_at.isoformat(),
            {
                "thread_id": envelope.thread_id,
                "to": envelope.from_addr,
                "message_id": envelope.message_id,
                "subject": envelope.subject,
            },
        )

    async def _quarantine(
        self, run_id: str, envelope: EmailEnvelope, summary: RunSummary
    ) -> None:
        item_id = f"quarantine_{uuid.uuid4().hex[:10]}"
        payload = {
            "category": "suspicious",
            "message_id": envelope.message_id,
            "subject": envelope.subject,
            "reasons": list(dict.fromkeys(summary.reasons)),
            "holding_reply_sent": False,
            "draft_created": False,
        }
        self.store.add_deferred_item(
            item_id, run_id, envelope.thread_id, payload
        )
        self.bus.emit(
            run_id,
            "screen",
            "quarantine_digest_item_added",
            {"deferred_item_id": item_id, "category": "suspicious"},
        )

    async def _defer(
        self,
        run_id: str,
        envelope: EmailEnvelope,
        summary: RunSummary,
        reasons: list[str],
        *,
        send_holding_reply: bool | None = None,
        outcome: str = "DEFERRED",
        thread_status: str | None = None,
    ) -> None:
        if outcome not in {"DEFERRED", "COMPENSATED"}:
            raise ValueError(f"invalid deferred outcome: {outcome}")
        if thread_status not in {None, "closed", "rescheduling"}:
            raise ValueError(f"invalid deferred thread status: {thread_status}")
        subject, body = render_holding_reply()
        item_id = f"defer_{uuid.uuid4().hex[:10]}"
        payload = {
            "message_id": envelope.message_id,
            "subject": envelope.subject,
            "reasons": list(dict.fromkeys(reasons)),
            "holding_reply_sent": False,
            "draft_created": False,
        }
        self.store.add_deferred_item(item_id, run_id, envelope.thread_id, payload)
        previous = self.store.get_thread_state(envelope.thread_id)
        previous_sender_matches = bool(
            previous
            and previous["payload"].get("sender", "").strip().lower()
            == envelope.from_addr.strip().lower()
        )
        preserve_thread_state = bool(
            previous
            and (
                previous["status"] in {"confirmed", "rescheduling"}
                or (previous["status"] == "awaiting_sender" and not previous_sender_matches)
            )
        )
        if thread_status is not None:
            self.store.set_thread_state(
                envelope.thread_id,
                run_id,
                thread_status,
                {
                    "deferred_item_id": item_id,
                    "sender": envelope.from_addr,
                    "reasons": payload["reasons"],
                },
            )
        elif not preserve_thread_state:
            self.store.set_thread_state(
                envelope.thread_id,
                run_id,
                "closed",
                {"deferred_item_id": item_id, "reasons": payload["reasons"]},
            )
        self.bus.emit(
            run_id,
            "act",
            "deferred_item_added",
            {"deferred_item_id": item_id, "reasons": payload["reasons"]},
        )

        sent = None
        should_send_holding_reply = (
            self.owner_policy.send_holding_reply
            if send_holding_reply is None
            else send_holding_reply
        )
        if should_send_holding_reply:
            sent = await self._act(
                run_id,
                "act",
                "mail.send_reply",
                {
                    "thread_id": envelope.thread_id,
                    "to": envelope.from_addr,
                    "cc": [],
                    "bcc": [],
                    "subject": subject,
                    "body": body,
                    "in_reply_to": envelope.message_id,
                    "references": envelope.message_id,
                },
                envelope,
            )
        if sent is None or not sent.allowed or not sent.executed:
            draft = await self._act(
                run_id,
                "act",
                "mail.draft_reply",
                {
                    "thread_id": envelope.thread_id,
                    "to": envelope.from_addr,
                    "subject": subject,
                    "body": body,
                },
                envelope,
            )
            payload["draft_created"] = draft.allowed and draft.executed
        payload["holding_reply_sent"] = bool(sent and sent.allowed and sent.executed)
        self.store.update_deferred_item(item_id, payload)
        summary.outcome = outcome
        summary.decision = "DEFER"
        for reason in payload["reasons"]:
            if reason not in summary.reasons:
                summary.reasons.append(reason)

    async def _gate_downgrade(
        self,
        run_id: str,
        envelope: EmailEnvelope,
        summary: RunSummary,
        gate: GatewayResult,
        *,
        send_holding_reply: bool | None = None,
    ) -> None:
        await self._defer(
            run_id,
            envelope,
            summary,
            [f"{gate.decision.verdict}: {gate.decision.explanation}"] + gate.decision.rule_ids,
            send_holding_reply=send_holding_reply,
        )

    async def _send(
        self,
        run_id: str,
        envelope: EmailEnvelope,
        summary: RunSummary,
        intent: MeetingIntent,
        subject: str,
        body: str,
        slots: list[SlotCandidate],
    ) -> GatewayResult | None:
        result = await self._act(
            run_id,
            "act",
            "mail.send_reply",
            {
                "thread_id": envelope.thread_id,
                "to": envelope.from_addr,
                "cc": [],
                "bcc": [],
                "subject": subject,
                "body": body,
                "in_reply_to": envelope.message_id,
                "references": envelope.message_id,
            },
            envelope,
        )
        if result.allowed:
            return result
        await self._gate_downgrade(
            run_id, envelope, summary, result, send_holding_reply=False
        )
        return None

    async def _label(self, run_id: str, envelope: EmailEnvelope, label: str) -> None:
        await self._act(
            run_id,
            "act",
            "mail.label",
            {"message_id": envelope.message_id, "label": label},
            envelope,
        )

    async def _read_busy(
        self, run_id: str, envelope: EmailEnvelope
    ) -> list[dict[str, Any]] | None:
        now = envelope.received_at
        horizon = now + timedelta(days=self.prefs.horizon_days)
        action = new_action(
            run_id,
            "schedule",
            "calendar.freebusy",
            {"start_utc": now.isoformat(), "end_utc": horizon.isoformat()},
            envelope.message_id,
        )
        result = await self.gateway.execute(action, self.runtime, envelope)
        if not result.allowed:
            return None
        return list(result.result or [])

    async def _verify_booking(
        self, run_id: str, envelope: EmailEnvelope, summary: RunSummary
    ) -> None:
        booking = summary.booking or {}
        event_id = booking.get("event_id")
        read_back = await self._act(
            run_id, "verify", "calendar.get_own_event", {"event_id": event_id}, envelope, fresh=True
        )
        event = read_back.result if read_back.allowed else None
        problems: list[str] = []
        if not event or event.get("status") != "confirmed":
            problems.append("confirmed event not found on read-back")
        else:
            if event.get("start_utc") != booking.get("start_utc"):
                problems.append("event start does not match the confirmed slot")
            if event.get("agent_tag") != AGENT_TAG:
                problems.append("event is not agent-tagged")

        if read_back.allowed and read_back.executed and event:
            if event.get("end_utc") != booking.get("end_utc"):
                problems.append("event end does not match the confirmed slot")
            busy = await self._act(
                run_id,
                "verify",
                "calendar.freebusy",
                {"start_utc": booking["start_utc"], "end_utc": booking["end_utc"]},
                envelope,
                fresh=True,
            )
            if not busy.allowed or not busy.executed:
                problems.append("post-commit free/busy verification was unavailable")
            else:
                for interval in busy.result or []:
                    if interval.get("event_id") == event_id:
                        continue
                    if interval["start_utc"] < booking["end_utc"] and interval["end_utc"] > booking["start_utc"]:
                        problems.append("overlap detected on post-commit verification")
                        break

        if problems:
            summary.errors.extend(problems)
            compensation = await self._act(
                run_id, "verify", "calendar.cancel_own_hold", {"event_id": event_id}, envelope
            )
            compensation_succeeded = bool(
                compensation.allowed
                and compensation.executed
                and (compensation.result or {}).get("ok", True)
            )
            if not compensation_succeeded:
                problems.append("compensating cancellation could not be verified")
                summary.errors.append("compensating cancellation could not be verified")
            self.bus.emit(
                run_id,
                "verify",
                "verification_failed",
                {
                    "problems": problems,
                    "compensation_succeeded": compensation_succeeded,
                },
            )
            await self._defer(
                run_id,
                envelope,
                summary,
                problems,
                outcome="COMPENSATED" if compensation_succeeded else "DEFERRED",
                thread_status="closed" if compensation_succeeded else "rescheduling",
            )
        else:
            self.bus.emit(run_id, "verify", "verified", {"event_id": event_id})

    # ==================================================================
    # helpers
    # ==================================================================
    async def _act(
        self,
        run_id: str,
        stage: str,
        tool: str,
        args: dict[str, Any],
        envelope: EmailEnvelope,
        fresh: bool = False,
        cleanup: bool = False,
    ) -> GatewayResult:
        action = new_action(run_id, stage, tool, args, envelope.message_id)
        result = await self.gateway.execute(
            action, self.runtime, envelope, fresh=fresh, cleanup=cleanup
        )
        if result.allowed and result.executed:
            if tool == "calendar.create_hold":
                event_id = (result.result or {}).get("event_id")
                if event_id:
                    self._tentative_holds.setdefault(run_id, set()).add(str(event_id))
            elif tool in {"calendar.confirm_event", "calendar.cancel_own_hold"} and (
                result.result or {}
            ).get("ok", True):
                event_id = str(args.get("event_id") or "")
                self._tentative_holds.get(run_id, set()).discard(event_id)
            elif tool == "mail.draft_reply":
                draft_path = (result.result or {}).get("path")
                if draft_path:
                    self._run_drafts.setdefault(run_id, set()).add(Path(draft_path))
        return result

    async def _cleanup_killed_run(
        self, run_id: str, envelope: EmailEnvelope
    ) -> None:
        for event_id in sorted(self._tentative_holds.pop(run_id, set())):
            result = await self._act(
                run_id,
                "verify",
                "calendar.cancel_own_hold",
                {"event_id": event_id},
                envelope,
                cleanup=True,
            )
            if result.allowed and result.executed and (result.result or {}).get("ok", True):
                self.kill.record_rolled_back_hold(event_id)
            else:
                detail = result.decision.explanation
                self.kill.record_cleanup_failure(f"hold {event_id}: {detail}")
                logger.error(
                    "kill cleanup could not roll back a tentative hold",
                    extra={"run_id": run_id, "event_id": event_id, "reason": detail},
                )

        drafts_dir = self.settings.drafts_dir.resolve()
        for draft_path in sorted(self._run_drafts.pop(run_id, set())):
            resolved_path = draft_path.resolve()
            if not resolved_path.is_relative_to(drafts_dir):
                detail = f"draft path is outside the configured drafts directory: {resolved_path}"
                self.kill.record_cleanup_failure(detail)
                logger.error(
                    "kill cleanup refused to remove an out-of-scope draft",
                    extra={"run_id": run_id, "path": str(resolved_path)},
                )
                continue
            try:
                resolved_path.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                detail = f"could not discard draft {resolved_path}: {type(error).__name__}: {error}"
                self.kill.record_cleanup_failure(detail)
                logger.error(
                    "kill cleanup could not discard a draft",
                    extra={"run_id": run_id, "path": str(resolved_path), "error": detail},
                )
            else:
                self.kill.record_discarded_draft(str(resolved_path))

    def _enter(self, run_id: str, number: int, name: str) -> None:
        logger.debug(
            "stage started",
            extra={"run_id": run_id, "step_id": f"{number}_{name}", "stage": name},
        )
        self.bus.emit(
            run_id,
            f"{number}_{name}",
            "stage_start",
            {"stage": number, "name": name, "status": "running"},
        )

    def _leave(self, run_id: str, number: int, name: str, status: str = "ok") -> None:
        logger.debug(
            "stage finished",
            extra={
                "run_id": run_id,
                "step_id": f"{number}_{name}",
                "stage": name,
                "status": status,
            },
        )
        self.bus.emit(
            run_id,
            f"{number}_{name}",
            "stage_end",
            {"stage": number, "name": name, "status": status},
        )

    def _record_decision(self, run_id: str, summary: RunSummary, decision: Decision) -> None:
        summary.decision = decision.kind
        self.bus.emit(
            run_id,
            "decide",
            "decision",
            {
                "kind": decision.kind,
                "reasons": decision.reasons,
                "slots": [slot.model_dump(mode="json") for slot in decision.slots],
            },
        )

    def _finalize(self, summary: RunSummary) -> None:
        context = self._contexts.pop(summary.run_id, None)
        self._tentative_holds.pop(summary.run_id, None)
        self._run_drafts.pop(summary.run_id, None)
        if context is not None:
            import json

            path = self.settings.traces_dir / f"{summary.run_id}.context.json"
            path.write_text(json.dumps(context, indent=2, default=str), encoding="utf-8")
        summary.human_interventions = 0
        summary.minutes_saved = MINUTES_SAVED.get(summary.outcome, 0.0)
        summary.tool_calls = self.store.run_tool_calls(summary.run_id)
        run_events = self.store.events(summary.run_id)
        summary.triage_action = classify_action(summary.outcome, run_events)
        self.store.record_triage(
            summary.message_id,
            summary.run_id,
            summary.triage_category,
            summary.triage_action,
            summary.outcome,
        )
        self.bus.emit(
            summary.run_id, "record", "run_summary", summary.as_dict()
        )
        self.store.finish_run(
            summary.run_id,
            outcome=summary.outcome,
            decision=summary.decision,
            ended_at=_now(),
            tool_calls=summary.tool_calls,
            cost_usd=summary.cost_usd,
            human_interventions=0,
            minutes_saved=summary.minutes_saved,
            summary=summary.as_dict(),
        )
        self.bus.append_run_summary(summary.as_dict())
        self.store.bump_total("runs", 1)
        self.store.bump_total("minutes_saved", summary.minutes_saved)
        logger.info(
            "run finished",
            extra={
                "run_id": summary.run_id,
                "step_id": "record",
                "outcome": summary.outcome,
                "decision": summary.decision,
            },
        )

    def _finish_duplicate(self, message_id: str) -> RunSummary:
        summary = RunSummary(
            run_id=f"run_{uuid.uuid4().hex[:12]}",
            message_id=message_id,
            outcome="DUPLICATE",
            decision="FILE",
            reasons=["message already ingested (at-least-once delivery, exactly-once effects)"],
        )
        self.bus.emit(summary.run_id, "ingest", "duplicate_skipped", {"message_id": message_id})
        self._finalize(summary)
        return summary

    def _finish_malformed(self, detail: str) -> RunSummary:
        summary = RunSummary(
            run_id=f"run_{uuid.uuid4().hex[:12]}",
            message_id="unknown",
            outcome="QUARANTINED",
            decision="QUARANTINE",
            reasons=[f"malformed message: {detail}"],
        )
        self.bus.emit(summary.run_id, "ingest", "malformed", {"detail": detail})
        self._finalize(summary)
        return summary


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

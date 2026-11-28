"""Coarse inbox categories for owner reporting; decision safety remains in the pipeline."""

from __future__ import annotations

import re
from typing import Any

from ..schemas import EmailEnvelope, MeetingIntent

QUESTION_START = re.compile(r"^(what|when|where|who|why|how|can|could|would|is|are|do|does)\b")
NEWSLETTER_HINT = re.compile(r"\b(newsletter|weekly digest|unsubscribe|promotion|special offer)\b")


def classify_email(
    envelope: EmailEnvelope,
    intent: MeetingIntent | None = None,
    screening: Any | None = None,
    prefilter_reason: str = "",
) -> str:
    if screening is not None and (
        screening.quarantine or screening.spoof or screening.injection_score >= 0.5
    ):
        return "suspicious"
    reason = prefilter_reason.lower()
    flags = {flag.lower() for flag in envelope.header_flags}
    domain = envelope.from_addr.rsplit("@", 1)[-1].lower()
    if (
        "blocked sender domain" in reason
        or "rate limit" in reason
        or "spam" in reason
        or "spam" in flags
        or "abuse" in flags
    ):
        return "spam"
    if (
        flags.intersection({"list_unsubscribe", "precedence_bulk"})
        or "list mail" in reason
        or "bulk precedence" in reason
        or NEWSLETTER_HINT.search(envelope.subject)
    ):
        return "newsletter"
    if intent is not None:
        if intent.kind in {"meeting_request", "reschedule", "cancel", "slot_selection"}:
            return "meeting"
        if intent.kind == "not_meeting":
            return "fyi"
    text = f"{envelope.subject}\n{envelope.body_text}".strip().lower()
    if "?" in text or QUESTION_START.search(text):
        return "question"
    if intent is not None and intent.kind == "other":
        return "fyi"
    if domain and any(hint in domain for hint in ("newsletter", "marketing", "promo")):
        return "newsletter"
    return "fyi"


def classify_action(outcome: str, events: list[dict[str, Any]]) -> str:
    if outcome in {"SKIPPED", "DUPLICATE"}:
        return "ignore"
    if outcome == "QUARANTINED":
        return "quarantine"
    if outcome == "FILED":
        return "file"
    for event in events:
        if (
            event.get("type") == "tool_call"
            and event.get("payload", {}).get("tool") == "mail.send_reply"
        ):
            return "auto-reply"
    if outcome == "DEFERRED":
        return "defer"
    return outcome.lower().replace("_", "-")

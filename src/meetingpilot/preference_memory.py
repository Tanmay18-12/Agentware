"""Bounded, explicit sender preferences used only as missing meeting defaults."""

from __future__ import annotations

import re

from .schemas import MeetingIntent

_PREFERENCE_RE = re.compile(
    r"\b(?:i|we)\s+(?:(?:usually|typically|generally)\s+)?prefer\s+"
    r"(?:a\s+)?(?P<minutes>\d{1,3})\s*[- ]?\s*(?:minutes?|mins?)\b",
    re.IGNORECASE,
)
_DURATION_MENTION_RE = re.compile(
    r"\b(?:\d+(?:\.\d+)?\s*(?:minutes?|mins?|hours?|hrs?)|"
    r"half(?: an)? hour|an hour|one hour|two hours)\b",
    re.IGNORECASE,
)


def extract_explicit_duration_preference(
    body: str, allowed_durations: tuple[int, ...], max_duration_min: int | None
) -> int | None:
    """Extract one clear first-person preference, never an inferred meeting duration."""
    matches = {int(match.group("minutes")) for match in _PREFERENCE_RE.finditer(body)}
    if len(matches) != 1:
        return None
    duration = matches.pop()
    if duration not in allowed_durations:
        return None
    if max_duration_min is not None and duration > max_duration_min:
        return None
    return duration


def apply_sender_duration_preference(
    intent: MeetingIntent,
    body: str,
    duration_min: int | None,
    allowed_durations: tuple[int, ...],
    max_duration_min: int | None,
) -> tuple[MeetingIntent, bool]:
    """Fill a missing meeting duration without replacing an explicit request."""
    if (
        intent.kind != "meeting_request"
        or duration_min is None
        or duration_min not in allowed_durations
        or (max_duration_min is not None and duration_min > max_duration_min)
        or _DURATION_MENTION_RE.search(body)
    ):
        return intent, False
    return intent.model_copy(update={"duration_min": duration_min}), True

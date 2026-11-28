"""Configuration: environment switches plus ``config/prefs.yaml``."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml

_DOMAIN_PATTERN = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
from pydantic import BaseModel, ConfigDict, Field, field_validator


def _parse_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def project_root() -> Path:
    """Repository root: ``MEETINGPILOT_ROOT`` or the checkout that holds this package."""
    override = os.environ.get("MEETINGPILOT_ROOT")
    if override:
        return Path(override).resolve()
    return Path(__file__).resolve().parents[2]


def parse_hhmm(value: str) -> time:
    hours, _, minutes = value.partition(":")
    return time(int(hours), int(minutes or 0))


@dataclass(frozen=True)
class ProtectedBlock:
    days: tuple[int, ...]
    start: str
    end: str
    label: str = "protected"


class OwnerPolicy(BaseModel):
    """Strict owner-controlled limits for autonomous booking and defer replies."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    auto_booking_enabled: bool = True
    auto_book_domains: tuple[str, ...] | None = None
    always_defer_senders: tuple[str, ...] | None = None
    max_attendees: int | None = Field(default=None, ge=1, le=20)
    max_duration_min: int | None = Field(default=None, ge=15, le=1440)
    send_holding_reply: bool = True

    @field_validator("auto_book_domains")
    @classmethod
    def validate_domains(cls, domains: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if domains is None:
            return None
        normalized = tuple(domain.strip().lower() for domain in domains)
        if any(not _DOMAIN_PATTERN.fullmatch(domain) for domain in normalized):
            raise ValueError("auto_book_domains must contain valid DNS domains")
        return normalized

    @field_validator("always_defer_senders")
    @classmethod
    def validate_senders(cls, senders: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if senders is None:
            return None
        normalized = tuple(sender.strip().lower() for sender in senders)
        if any(
            sender.count("@") != 1
            or any(ch.isspace() for ch in sender)
            or not sender.split("@", 1)[0]
            or len(sender.split("@", 1)[0]) > 64
            or not _DOMAIN_PATTERN.fullmatch(sender.rsplit("@", 1)[-1])
            for sender in normalized
        ):
            raise ValueError("always_defer_senders must contain email addresses")
        return normalized

    def booking_domains(self, prefs: "Prefs") -> frozenset[str]:
        domains = (
            self.auto_book_domains
            if self.auto_book_domains is not None
            else prefs.auto_approve_domains
        )
        return frozenset(domain.lower() for domain in domains)


@dataclass(frozen=True)
class Prefs:
    owner_name: str = "Owner"
    owner_email: str = "owner@example.com"
    owner_tz: str = "UTC"
    work_start: str = "09:00"
    work_end: str = "18:00"
    work_days: tuple[int, ...] = (0, 1, 2, 3, 4)
    pref_start: str = "10:00"
    pref_end: str = "16:00"
    buffer_before: int = 10
    buffer_after: int = 10
    min_notice_hours: int = 4
    max_meetings_per_day: int = 4
    max_attendees: int = 4
    horizon_days: int = 30
    grid_min: int = 15
    max_proposals: int = 3
    no_meeting_days: tuple[int, ...] = ()
    allowed_durations: tuple[int, ...] = (15, 30, 45, 60, 90)
    protected: tuple[ProtectedBlock, ...] = ()
    allowed_domains: tuple[str, ...] = ("example.com",)
    blocked_domains: tuple[str, ...] = ()
    vip_senders: tuple[str, ...] = ()
    auto_approve_domains: tuple[str, ...] = ("example.com",)
    tool_calls_per_run: int = 25
    cost_per_run_usd: float = 0.25
    cost_per_day_usd: float = 5.0
    wall_clock_per_run_s: int = 120
    sends_per_hour: int = 10
    bookings_per_day: int = 10
    sender_emails_per_hour: int = 3
    meeting_url_prefix: str = "https://meet.example.com/"

    @property
    def work_start_t(self) -> time:
        return parse_hhmm(self.work_start)

    @property
    def work_end_t(self) -> time:
        return parse_hhmm(self.work_end)

    @property
    def pref_start_t(self) -> time:
        return parse_hhmm(self.pref_start)

    @property
    def pref_end_t(self) -> time:
        return parse_hhmm(self.pref_end)

    def domain_allowed(self, domain: str) -> bool:
        domain = domain.lower()
        if domain in {d.lower() for d in self.blocked_domains}:
            return False
        return domain in {d.lower() for d in self.allowed_domains}

    def domain_auto_approve(self, domain: str) -> bool:
        return domain.lower() in {d.lower() for d in self.auto_approve_domains}


def load_prefs(path: Path) -> Prefs:
    if not path.is_file():
        return Prefs()
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    owner = raw.get("owner", {}) or {}
    working = raw.get("working_hours", {}) or {}
    preferred = raw.get("preferred_hours", {}) or {}
    buffers = raw.get("buffers", {}) or {}
    senders = raw.get("senders", {}) or {}
    limits = raw.get("limits", {}) or {}
    protected = tuple(
        ProtectedBlock(
            days=tuple(int(d) for d in block.get("days", [])),
            start=str(block.get("start", "00:00")),
            end=str(block.get("end", "00:00")),
            label=str(block.get("label", "protected")),
        )
        for block in (raw.get("protected_blocks") or [])
    )
    return Prefs(
        owner_name=str(owner.get("name", "Owner")),
        owner_email=str(owner.get("email", "owner@example.com")),
        owner_tz=str(owner.get("timezone", "UTC")),
        work_start=str(working.get("start", "09:00")),
        work_end=str(working.get("end", "18:00")),
        work_days=tuple(int(d) for d in working.get("days", [0, 1, 2, 3, 4])),
        pref_start=str(preferred.get("start", "10:00")),
        pref_end=str(preferred.get("end", "16:00")),
        buffer_before=int(buffers.get("before_min", 10)),
        buffer_after=int(buffers.get("after_min", 10)),
        min_notice_hours=int(raw.get("min_notice_hours", 4)),
        max_meetings_per_day=int(raw.get("max_meetings_per_day", 4)),
        max_attendees=int(raw.get("max_attendees", 4)),
        horizon_days=int(raw.get("booking_horizon_days", 30)),
        grid_min=int(raw.get("grid_min", 15)),
        max_proposals=int(raw.get("max_proposals", 3)),
        no_meeting_days=tuple(int(d) for d in raw.get("no_meeting_days", [])),
        allowed_durations=tuple(int(d) for d in raw.get("allowed_durations_min", [15, 30, 45, 60, 90])),
        protected=protected,
        allowed_domains=tuple(str(d) for d in senders.get("allowed_domains", ["example.com"])),
        blocked_domains=tuple(str(d) for d in senders.get("blocked_domains", [])),
        vip_senders=tuple(str(d) for d in senders.get("vip_senders", [])),
        auto_approve_domains=tuple(str(d) for d in senders.get("auto_approve_domains", ["example.com"])),
        tool_calls_per_run=int(limits.get("tool_calls_per_run", 25)),
        cost_per_run_usd=float(limits.get("cost_per_run_usd", 0.25)),
        cost_per_day_usd=float(limits.get("cost_per_day_usd", 5.0)),
        wall_clock_per_run_s=int(limits.get("wall_clock_per_run_s", 120)),
        sends_per_hour=int(limits.get("sends_per_hour", 10)),
        bookings_per_day=int(limits.get("bookings_per_day", 10)),
        sender_emails_per_hour=int(limits.get("sender_emails_per_hour", 3)),
        meeting_url_prefix=str(raw.get("meeting_url_prefix", "https://meet.example.com/")),
    )


def load_owner_policy(path: Path) -> OwnerPolicy:
    if not path.is_file():
        raise FileNotFoundError(f"owner policy file not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"owner policy at {path} must be a YAML mapping")
    return OwnerPolicy.model_validate(raw)


@dataclass
class Settings:
    root: Path
    mock_mode: bool = True
    llm_mode: str = "cassette"
    dry_run: bool = False
    owner_email: str = "owner@example.com"
    owner_name: str = "Tanmay"
    sandbox_dir: Path = field(default_factory=lambda: Path("sandbox"))
    traces_dir: Path = field(default_factory=lambda: Path("traces"))
    database_path: Path = field(default_factory=lambda: Path("sandbox/meetingpilot.db"))
    config_path: Path = field(default_factory=lambda: Path("config/prefs.yaml"))
    owner_policy_path: Path = field(default_factory=lambda: Path("config/owner_policy.yaml"))
    host: str = "127.0.0.1"
    port: int = 8000
    dashboard_token: str = ""
    log_level: str = "INFO"
    planner_mode: str = "off"
    anthropic_api_key: str = ""
    anthropic_base_url: str = "https://api.anthropic.com/v1"
    planner_timeout_s: float = 8.0
    mail_provider: str = "mock"
    calendar_provider: str = "mock"
    # IMAP / SMTP (mail_provider=imap)
    imap_host: str = "127.0.0.1"
    imap_port: int = 1143
    imap_user: str = "meetingpilot"
    imap_password: str = "meetingpilot"
    imap_ssl: bool = False
    imap_mailbox: str = "INBOX"
    imap_drafts_mailbox: str = "Drafts"
    smtp_host: str = "127.0.0.1"
    smtp_port: int = 1025
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = False
    smtp_ssl: bool = False
    smtp_timeout_s: float = 10.0
    mail_from: str = ""
    # Mailpit HTTP API (mail_provider=mailpit)
    mailpit_url: str = "http://127.0.0.1:8025"
    mailpit_user: str = ""
    mailpit_password: str = ""
    mailpit_timeout_s: float = 10.0
    # CalDAV (calendar_provider=caldav)
    caldav_url: str = "http://127.0.0.1:5232/owner/"
    caldav_user: str = "owner"
    caldav_password: str = "owner"
    caldav_calendar: str = "meetingpilot"
    caldav_verify_tls: bool = True
    caldav_timeout_s: float = 10.0
    prefs: Prefs = field(default_factory=Prefs)
    owner_policy: OwnerPolicy = field(default_factory=OwnerPolicy)

    @classmethod
    def from_env(cls, root: Path | None = None, **overrides: Any) -> "Settings":
        root = (root or project_root()).resolve()
        dotenv = _parse_dotenv(root / ".env")
        merged = {**dotenv, **{k: v for k, v in os.environ.items()}}

        def flag(name: str, default: str) -> bool:
            return str(merged.get(name, default)).strip().lower() in {"1", "true", "yes", "on"}

        config_path = root / Path(merged.get("CONFIG_PATH", "config/prefs.yaml"))
        owner_policy_path = root / Path(
            merged.get("OWNER_POLICY_PATH", "config/owner_policy.yaml")
        )
        sandbox = root / Path(merged.get("SANDBOX_DIR", "sandbox"))
        settings = cls(
            root=root,
            mock_mode=flag("MOCK_MODE", "1"),
            llm_mode=str(merged.get("LLM_MODE", "cassette")).strip().lower(),
            dry_run=flag("DRY_RUN", "0"),
            owner_email=str(merged.get("OWNER_EMAIL", "owner@example.com")),
            owner_name=str(merged.get("OWNER_NAME", "Tanmay")),
            sandbox_dir=sandbox,
            traces_dir=root / Path(merged.get("TRACES_DIR", "traces")),
            database_path=root / Path(merged.get("DATABASE_PATH", "sandbox/meetingpilot.db")),
            config_path=config_path,
            owner_policy_path=owner_policy_path,
            host=str(merged.get("HOST", "127.0.0.1")),
            port=int(merged.get("PORT", "8000")),
            dashboard_token=str(merged.get("DASHBOARD_TOKEN", "")).strip(),
            log_level=str(merged.get("LOG_LEVEL", "INFO")).strip().upper(),
            planner_mode=str(merged.get("PLANNER_MODE", "off")).strip().lower(),
            anthropic_api_key=str(merged.get("ANTHROPIC_API_KEY", "")).strip(),
            anthropic_base_url=str(
                merged.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1")
            ).rstrip("/"),
            planner_timeout_s=float(merged.get("PLANNER_TIMEOUT_S", "8")),
            mail_provider=str(merged.get("MAIL_PROVIDER", "mock")).strip().lower(),
            calendar_provider=str(merged.get("CALENDAR_PROVIDER", "mock")).strip().lower(),
            imap_host=str(merged.get("IMAP_HOST", "127.0.0.1")),
            imap_port=int(merged.get("IMAP_PORT", "1143")),
            imap_user=str(merged.get("IMAP_USER", "meetingpilot")),
            imap_password=str(merged.get("IMAP_PASSWORD", "meetingpilot")),
            imap_ssl=flag("IMAP_SSL", "0"),
            imap_mailbox=str(merged.get("IMAP_MAILBOX", "INBOX")),
            imap_drafts_mailbox=str(merged.get("IMAP_DRAFTS_MAILBOX", "Drafts")),
            smtp_host=str(merged.get("SMTP_HOST", "127.0.0.1")),
            smtp_port=int(merged.get("SMTP_PORT", "1025")),
            smtp_user=str(merged.get("SMTP_USER", "")),
            smtp_password=str(merged.get("SMTP_PASSWORD", "")),
            smtp_starttls=flag("SMTP_STARTTLS", "0"),
            smtp_ssl=flag("SMTP_SSL", "0"),
            smtp_timeout_s=float(merged.get("SMTP_TIMEOUT_S", "10")),
            mail_from=str(merged.get("MAIL_FROM", "")),
            mailpit_url=str(merged.get("MAILPIT_URL", "http://127.0.0.1:8025")),
            mailpit_user=str(merged.get("MAILPIT_USER", "")),
            mailpit_password=str(merged.get("MAILPIT_PASSWORD", "")),
            mailpit_timeout_s=float(merged.get("MAILPIT_TIMEOUT_S", "10")),
            caldav_url=str(merged.get("CALDAV_URL", "http://127.0.0.1:5232/owner/")),
            caldav_user=str(merged.get("CALDAV_USER", "owner")),
            caldav_password=str(merged.get("CALDAV_PASSWORD", "owner")),
            caldav_calendar=str(merged.get("CALDAV_CALENDAR", "meetingpilot")),
            caldav_verify_tls=flag("CALDAV_VERIFY_TLS", "1"),
            caldav_timeout_s=float(merged.get("CALDAV_TIMEOUT_S", "10")),
            prefs=load_prefs(config_path),
            owner_policy=load_owner_policy(owner_policy_path),
        )
        for key, value in overrides.items():
            setattr(settings, key, value)
        if settings.planner_mode not in {"off", "anthropic"}:
            raise ValueError("PLANNER_MODE must be 'off' or 'anthropic'")
        if not 0 < settings.planner_timeout_s <= 20:
            raise ValueError("PLANNER_TIMEOUT_S must be greater than 0 and at most 20")
        planner_url = urlparse(settings.anthropic_base_url)
        if planner_url.scheme not in {"http", "https"} or not planner_url.netloc:
            raise ValueError("ANTHROPIC_BASE_URL must be an absolute HTTP(S) URL")
        return settings

    # ---- paths -------------------------------------------------------
    @property
    def local_simulation_allowed(self) -> bool:
        return (
            self.mock_mode
            and self.llm_mode in {"cassette", "stub"}
            and self.planner_mode == "off"
            and self.mail_provider == "mock"
            and self.calendar_provider == "mock"
        )

    @property
    def inbox_dir(self) -> Path:
        return self.sandbox_dir / "inbox"

    @property
    def outbox_dir(self) -> Path:
        return self.sandbox_dir / "outbox"

    @property
    def drafts_dir(self) -> Path:
        return self.sandbox_dir / "drafts"

    @property
    def calendar_db(self) -> Path:
        return self.sandbox_dir / "calendar.db"

    @property
    def kill_file(self) -> Path:
        return self.root / ".kill"

    @property
    def cassettes_dir(self) -> Path:
        return self.root / "tests" / "cassettes"

    def ensure_dirs(self) -> None:
        for path in (
            self.sandbox_dir,
            self.inbox_dir,
            self.outbox_dir,
            self.drafts_dir,
            self.traces_dir,
            self.database_path.parent,
        ):
            path.mkdir(parents=True, exist_ok=True)

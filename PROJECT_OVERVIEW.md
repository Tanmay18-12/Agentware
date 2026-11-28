# MeetingPilot — Project Overview

> Technical knowledge base. Audit date: **2026-11-28**. Companion documents:
> [`DEVELOPMENT_GUIDE.md`](DEVELOPMENT_GUIDE.md) (how to run/debug) and
> [`PROJECT_STATUS.md`](PROJECT_STATUS.md) (what is done, broken, next).
> Everything here was verified against the tree at that date; items that could not be verified are
> labelled **unverified**.

## 1. What this project is

MeetingPilot is an **unattended meeting-scheduling agent** for the Hackathon Raptors ·
Agentware 2026 · Track T1 (Inbox & Calendar). It reads a meeting-request email, decides whether it
is safe to act, finds a conflict-free slot on the owner's calendar, books it, replies in-thread and
files a follow-up — or clarifies, defers to durable owner-attention state, or quarantines it.

The problem it solves: scheduling mail is high-volume, repetitive and adversarial. A naive
"LLM with email access" can be prompt-injected, can leak other meetings, can double-book, or can
email the wrong person. MeetingPilot keeps the model on a short leash: **the model only extracts
structured intent; deterministic Python decides and acts, and every side effect passes one policy
choke point.**

Intended user: a single calendar owner (demo persona `owner@example.com`, timezone
`Asia/Kolkata`), plus judges/operators who watch and can kill the agent from a dashboard.

### Objectives

1. Complete the meeting-request workflow end-to-end, offline.
2. Enforce guardrails in code, not prompts.
3. Demonstrate all four safety bonuses: guardrails, live monitoring, kill switch, audit trail.
4. Survive a 34-case adversarial Trap Pack.
5. Run with **zero API keys and zero network** by default (`MOCK_MODE=1`, `LLM_MODE=cassette`).

### What it can do right now

- Run the full 7-email demo offline (`make demo`) with BOOK / PROPOSE / slot-selection BOOK /
  QUARANTINE / DEFERRED / SKIP outcomes.
- Book, propose, clarify, defer safely, quarantine, file and skip, each with an audit trail.
- Screen prompt injection before any model or tool call; quarantine at score ≥ 0.5.
- Enforce P1–P10 at one gateway, with 429/500/timeout retries and fail-closed `BLOCK (PX)`.
- Kill a run mid-flight and require `resume --ack`.
- Replay a recorded decision, verify hash chains, explain a run.
- Serve a live dashboard (FastAPI + SSE + one static HTML page).
- Inspect each policy decision and its rule IDs, review week calendar states and tracked thread
  statuses, and monitor audit-backed autonomy metrics plus the kill-switch activity window.
- Simulate messages from local persona presets; simulations use the configured local/mock providers
  only, enforced by the API, and never contact a preset recipient.
- Run `uv run meetingpilot simulate-counterparties` for three scripted multi-turn negotiations
  (picky client, serial rescheduler, injection probe) through the local mock-mail pipeline. The
  scenarios are deterministic and require no separate persona-model service.
- Categorize each valid incoming message for triage counts and owner reporting.
- Persist and run follow-up jobs: one 24-hour sender nudge, booked-meeting reminder,
  post-meeting action-item record, and 17:00 owner-time digest.
- Continue proposal threads with sender-bound confirmation and safely reschedule only confirmed
  MeetingPilot-owned events, preserving the existing local time and duration for date-only replies.
- Restrict scheduler mail effects to the original sender/thread or the configured owner address.
- Remember an eligible sender's explicitly stated preferred duration in local SQLite, and use it
  only when a later meeting request omits duration. Explicit request values and owner policy win.
- Run `uv run python scripts/eval.py` for 21 deterministic mock-only scenarios with decision,
  autonomous-completion, and audit-chain rates; evaluation uses temporary isolated state.
- Run against real open-source providers: **Mailpit** (REST + SMTP), **IMAP/SMTP** servers, and
  **CalDAV** (Radicale). Mock remains the default.

### What is still incomplete

- Gmail / Google Calendar **OAuth** adapters (plan COULD tier) — use IMAP/CalDAV instead.
- Cancelling events, and rescheduling events the agent did not create (deliberate: always deferred).
- Attachment parsing (only "ignore non-`.ics`" exists), multi-user/shared calendars, i18n.
- CalDAV recurrence is expanded for free/busy (DAILY/WEEKLY/MONTHLY/YEARLY with `INTERVAL`, `COUNT`,
  `UNTIL`, `BYDAY` and `EXDATE`); `BYSETPOS`/`BYMONTHDAY` and per-observance `VTIMEZONE` selection are
  not implemented, and `list_events` keeps one row per series.
- Live LLM calls against a real provider were never executed (only a loopback stub test).

## 2. Technology stack

Runtime: **Python 3.14.8** (declared `requires-python >=3.11`), managed by **uv** (`uv.lock`
committed). No JavaScript build step; the dashboard is one HTML file with vanilla JS.

| Technology | Purpose | Where | Why chosen |
|---|---|---|---|
| Python 3.14 | Implementation language | `src/meetingpilot/**` | Async stdlib + strong typing; no Node toolchain needed |
| Pydantic 2.14.4 | Strict schemas (`extra='forbid'`) | `schemas.py` | Schema-validated LLM output is the core safety property |
| Pydantic owner policy | Strict versioned owner rules | `config.py`, `config/owner_policy.yaml` | Invalid or unknown policy values fail startup |
| FastAPI 0.165.0 | Dashboard API + SSE | `server.py` | Tiny surface, native async streaming |
| Uvicorn 0.54.0 | ASGI server | `cli.py:cmd_serve` | Standard FastAPI server |
| Starlette 1.10.0 | Transitive of FastAPI | via FastAPI | — |
| httpx 0.28.1 | Live LLM HTTP; Mailpit REST; CalDAV | `reader_llm.py`, `mailpit_mail.py`, `caldav_calendar.py` | One async client for all HTTP; easy to point at loopback |
| PyYAML 6.0.4 | `config/prefs.yaml` | `config.py` | Human-editable preferences |
| SQLite (`sqlite3` stdlib) | Runs, events, budgets, deferred items, idempotency, thread state, mock calendar | `event_bus.py`, `adapters/mock_calendar.py` | Zero-server persistence, transactional |
| `imaplib` / `smtplib` (stdlib) | Real mail | `adapters/imap_mail.py`, `smtp_mail.py` | No extra dependency, protocol-level control |
| `email` (stdlib) | RFC 822 parsing/building | ingest, mail adapters | Standard, robust |
| `zoneinfo` (stdlib) | DST-correct time math | scheduler/validator | tz database without pytz |
| `asyncio` (stdlib) | Concurrency, task cancellation, SSE fan-out | orchestrator, event bus, kill switch | Provider I/O has explicit abort callbacks where supported |
| Docker Compose | Local Mailpit + Radicale | `docker-compose.yml` | Judges run real providers with one command |
| pytest 9.2.0 + hypothesis 6.170.17 | Tests, property fuzzing | `tests/` | Hypothesis fuzzes gateway invariants |
| uv | Env + lockfile + runner | `pyproject.toml`, `uv.lock` | Fast, reproducible |

No frontend framework, bundler, database server, queue, cache, auth provider or third-party SaaS is
used. `fastapi` pulls `starlette`, `pydantic`, `anyio`, `h11`, `click`, `opentelemetry-api` etc.
transitively — those are **not** imported directly by project code.

Dependency check (verified with `uv tree --depth 1`): all seven direct dependencies are used.
No project import is missing from `pyproject.toml`. No version conflict was reported by uv.

## 3. Repository structure

```
.
├── AGENT.md                  # agent invariants, stage/tool tables, failure matrix
├── SAFETY.md                 # the 4 safety features: rule → code → test → trap case
├── README.md                 # quick start, architecture, tests, limits, real providers
├── PROJECT_OVERVIEW.md       # this document
├── DEVELOPMENT_GUIDE.md      # run/debug handbook
├── PROJECT_STATUS.md         # status, bugs, roadmap
├── .agentware.toml           # track T1 + name + pitch (submission metadata)
├── pyproject.toml / uv.lock  # deps, console script, pytest config
├── Makefile                  # setup / seed / demo / test / serve / infra
├── .env.example              # every supported env var (mock defaults + real providers)
├── config/prefs.yaml         # owner, hours, buffers, protected blocks, sender policy, budgets
├── config/owner_policy.yaml  # strict booking domains, defer rules and autonomous-action limits
├── docker-compose.yml        # Mailpit + Radicale for the real adapters
├── deploy/radicale/config    # Radicale auth=none, owner_only rights
├── scripts/
│   ├── seed_demo.py          # CLI wrapper around demo_world.seed
│   └── send_sample_email.py  # deliver a realistic meeting request over SMTP
├── static/index.html         # dashboard (vanilla JS, SSE, no build)
├── src/meetingpilot/
│   ├── config.py             # Settings/Prefs dataclasses, env + YAML loading
│   ├── schemas.py            # all Pydantic models (envelope, intent, action, event…)
│   ├── event_bus.py          # SQLite state (including timers/triage) + hash-chained event bus
│   ├── job_scheduler.py      # persisted sender nudges, meeting reminders, digest, wrap-up
│   ├── kill_switch.py        # .kill/KILL sentinels, provider cancellation, halt report
│   ├── policy_gateway.py     # P1–P10/PX, tool registry, guards, retries, dry-run
│   ├── orchestrator.py       # 10-stage run, decisions, actions, verify, deferred owner items
│   ├── cli.py                # argparse commands, provider selection, watch loops
│   ├── server.py             # FastAPI app + SSE + dashboard state + scheduler worker
│   ├── demo_world.py         # deterministic seed: calendar, 7 emails, cassettes
│   ├── pipeline/
│   │   ├── ingest.py         # .eml/.json → EmailEnvelope, HTML strip, dedupe
│   │   ├── prefilter.py      # loop/bulk/no-reply/self/blocked/rate-limit drops
│   │   ├── screen.py         # injection score, spoof/auth checks, risk flags
│   │   ├── reader_llm.py     # live|cassette|stub intent extraction; rule-based fallback
│   │   ├── validator.py      # duration/attendee/future/horizon/DST validation, tz resolution
│   │   ├── scheduler.py      # phrase parsing, intervals, grid search, scoring
│   │   ├── triage.py         # reporting categories/actions; safety remains in pipeline
│   │   └── composer.py       # deterministic replies + OutputGuard
│   └── adapters/
│       ├── base.py           # ProviderError taxonomy + Mail/Calendar protocols
│       ├── mock_mail.py      # sandbox/inbox|outbox|drafts files
│       ├── mock_calendar.py  # SQLite calendar + free/busy + own-hold lifecycle
│       ├── smtp_mail.py      # SMTP send + .eml mirror + header/loop protection
│       ├── imap_mail.py      # IMAP read/draft/label-copy + SMTP reply
│       ├── mailpit_mail.py   # Mailpit REST read + SMTP reply
│       ├── caldav_calendar.py# CalDAV REPORT/PUT/GET + minimal iCalendar codec
│       └── fault_injector.py # latency/429/500/timeout/malformed/partial proxy
├── tests/                    # 180 tests (see DEVELOPMENT_GUIDE.md §5)
│   ├── helpers.py            # isolated mock world, time tokens, busy seeding
│   ├── test_policy_gateway.py, test_scheduler_dst.py, test_job_scheduler.py, test_triage.py
│   ├── test_replay_and_audit.py, test_reader_live.py, test_real_adapters.py
│   ├── cassettes/*.json      # recorded intents keyed by sha256(message_id)[:16]
│   └── trap_pack/{cases.json,test_trap_pack.py} + trap_pack_report.json
├── sandbox/                  # runtime mailbox/calendar/DB (gitignored)
└── traces/                   # audit JSONL + context snapshots + index (gitignored)
```

`tests/trap_pack_report.json` is regenerated by the suite (a test writes it), so it is a build
artifact kept for submission.

## 4. High-level architecture

```mermaid
flowchart LR
  subgraph Triggers
    A[sandbox .eml/.json] --> O
    B[CLI inject] --> O
    C[IMAP / Mailpit polling] --> O
    D[dashboard simulation] --> O
    T[watcher / dashboard timer worker] --> S[Persisted job scheduler]
  end
  O[Orchestrator<br/>10 stages] -->|ActionRequest| G[PolicyGateway<br/>P1–P10, PX]
  G -->|ALLOW| M[Mail adapter]
  G -->|ALLOW| K[Calendar adapter]
  G -->|GATE/BLOCK| Q[Lower-risk action or DEFERRED owner item]
  S -->|gateway-scoped reminder, nudge, digest| G
  O -->|every event| E[EventBus]
  E --> J[(traces/*.jsonl<br/>hash chain)]
  E --> S[(sandbox/meetingpilot.db)]
  E -->|SSE| W[dashboard]
  R[ReaderLLM<br/>0 tools] -->|MeetingIntent| O
```

**Invariants** (enforced, see `AGENT.md`):

1. **LLM proposes, code disposes.** Only `pipeline/reader_llm.py` sees raw email text; it returns a
   `MeetingIntent` and gets no tools.
2. **One choke point.** `orchestrator.py` imports no provider; every effect is an `ActionRequest`
   through `PolicyGateway.execute()` (`policy_gateway.py:140`).
3. **Fail closed, autonomously.** Any exception, schema failure, ambiguity, low confidence or
   blocked action selects a lower-risk action or a `DEFERRED` digest item; suspicious mail is
   quarantined without reply.
4. **Offline first.** Mock providers and cassette/stub LLM are defaults.
5. **Kill switch everywhere.** Checked before LLM call, every tool call and between retries.

## 5. End-to-end execution flow

Entry points:

- `meetingpilot` console script → `cli.main()` (`cli.py:397`) → `build_services()` (`cli.py:42`).
- `uvicorn meetingpilot.server:app` → module-level `create_app()` (`server.py:175`).
- Tests call `Orchestrator.handle()` directly through `tests/helpers.make_world()`.

`build_services` chooses adapters from `MAIL_PROVIDER` (`mock|imap|mailpit`) and
`CALENDAR_PROVIDER` (`mock|caldav`), builds `EventBus`, `KillSwitch`, then `Orchestrator`
(`cli.py:42-84`).

`Orchestrator.handle()` (`orchestrator.py:135`):

1. Generates `run_id`, inserts the run row, emits `run_start`.
2. Runs kill-aware stages as an asyncio task and watches it for sentinels.
3. On kill cancellation, cleans up only tracked tentative holds/drafts before reporting `HALTED`;
   on any other exception marks `DEFERRED`
   (fail closed) and emits `run_error`.
4. `_finalize()` writes the trace context, summary, counters and audit events.

Stages (`orchestrator.py:210-380`):

| # | Stage | Code | Key behaviour |
|---|---|---|---|
| 1 | ingest | `pipeline/ingest.py` | bytes ≤512 KB, HTML→text, hidden text/zero-width detection, 8000-char body cap, Message-ID dedupe via SQLite |
| 2 | prefilter | `pipeline/prefilter.py` | skip auto-submitted / list / bulk / no-reply / self / blocked domain / sender >3 per hour |
| 3 | screen | `pipeline/screen.py` | weighted injection score, Reply-To/Return-Path mismatch, SPF/DKIM/DMARC failures, money/legal flags; spoof or score ≥0.5 ⇒ QUARANTINE before model/tool |
| 4 | reader | `pipeline/reader_llm.py` | streamed live OpenAI-compatible call or cassette or rule-based stub; bounded transient retries; one JSON/schema repair attempt; failure ⇒ DEFER |
| 5 | validate | `pipeline/validator.py` | duration 10–180, attendee cap (soft), past/horizon, DST gap/ambiguity, ambiguity list; hard fail ⇒ CLARIFY |
| 6 | schedule | `pipeline/scheduler.py` | parse phrases, build work/buffer/lunch/deep-work intervals, 15-min grid, score, max 3; exact window fully booked ⇒ fallback to next 5 working days |
| 7 | decide | `orchestrator.py` | spoof/QUARANTINE → FILE/CANCEL/reschedule/slot-selection → owner-policy/hard risks → ambiguity CLARIFY → soft risks → exact-slot BOOK/PROPOSE → BOOK; uncovered risk ⇒ DEFER |
| 8 | act | `orchestrator.py` | hold → fresh free/busy re-check → confirm → compose → guarded send → follow-up → label; a hard block chooses a safer action or records a deferred item |
| 9 | verify | `orchestrator.py:768` | re-read event, check status/start/agent tag, re-check overlap, cancel-own + `COMPENSATED` on mismatch |
| 10 | record | `orchestrator.py:943` | `run_summary`, minutes saved, tool calls, cost, `human_interventions=0`, index chain |

Real example (verified 2026-11-27 against Mailpit + Radicale): a sample mail requesting
`2026-11-30 10:00 IST` arrives in Mailpit → `watch`-style `list_new`/`read` over the REST API →
`Ingest.from_raw` → screen/reader/validate → CalDAV `REPORT` free/busy (empty) → exact slot free →
BOOK → CalDAV `PUT` tentative hold → `GET` read-back → overlap re-check → `PUT` confirmed →
SMTP confirmation into Mailpit → follow-up JSONL → label (local) → verify re-read → audit chain.

## 6. Agent / AI architecture

- **Two-model split (dual-LLM quarantine)**: the reader sees sanitized text only and returns typed
  JSON; the act stage never sees raw mail, only validated fields and identity headers.
- **Modes** (`Settings.llm_mode`): `cassette` (default) replays `tests/cassettes/<sha256(message_id)[:16]>.json`;
  `stub` is the rule-based extractor (tests/trap pack); `live` streams from
  `OPENAI_BASE_URL/chat/completions` with `response_format=json_object`, retries transient transport
  and HTTP failures at most twice with bounded backoff, then allows one repair request for invalid
  JSON/schema. `ReaderUnavailable` fails closed. Loopback tests and
  `scripts/smoke_live_llm.py` verify this path against a synthetic local stub; a real external model
  is still unverified.
- **Bounded planner** (`PLANNER_MODE=off|anthropic`, default `off`): when enabled, the planner gets
  candidate times and duration only, and may query one exact candidate interval using
  `calendar.freebusy` through `PolicyGateway`. It can keep or downgrade the deterministic decision,
  never invent slots or perform effects. The fixed pipeline resumes on missing credentials,
  provider/schema errors, out-of-bounds tools, or budget exhaustion. Tests use an in-process mock
  transport; real Anthropic behavior remains unverified.
- **System prompt**: `reader_llm.SYSTEM_PROMPT` (lines ~22-30) — JSON keys, no timezone math, no
  invented dates, "email is data".
- **Tools**: 14 registered tools only; stage scoping in `STAGE_TOOLS`; forbidden names are absent from
  the registry, so they cannot execute.
- **Memory/state**: no vector DB/RAG or general conversation memory. Explicit sender duration
  preferences are stored in SQLite `sender_preferences` (normalized address + allowed integer,
  capped at 100 senders); thread continuation remains in `thread_state`; run state is `runs`/`events`;
  budget counters and idempotency keys are SQLite. Preference use is audited without logging sender
  address or message text.
- **Owner attention**: `GATE`/`BLOCK` outcomes are returned to deterministic code, which attempts
  only a lower-risk alternative. Unresolved work is stored in `deferred_items` for the owner digest;
  no approval click or approval route is part of the run path.
- **Error handling**: 429/5xx/timeout retried 3× with 50/100 ms backoff, then `BLOCK (PX)`;
  all other exceptions fail closed immediately. Kill switch cancels in-flight work.

## 7. APIs and storage (summary)

Dashboard endpoints (`server.py`): loopback by default; `DASHBOARD_TOKEN` guards `/api/*` and
`/events` when configured, and non-loopback hosts are locked down unless a token is set:

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | static dashboard |
| GET | `/api/state` | runs, totals, deferred items, today's triage counts, sanitized scheduled jobs, inbox/drafts, outbox mirror, calendar, mode |
| GET | `/events` | SSE stream (live events + 10 s pings) |
| POST | `/api/kill` | trip kill switch |
| POST | `/api/resume` | clear HALTED (ack implied by endpoint) |
| POST | `/api/inject` | process a sample name or inline email JSON |

SQLite `sandbox/meetingpilot.db` tables: `events`, `runs`, `idempotency`, `seen_messages`,
`watch_cursors`, `window_counters`, `totals`, `deferred_items`, `thread_state`, `scheduled_jobs`,
`triage_records`, and `sender_preferences` (`event_bus.py`).
Mock calendar `sandbox/calendar.db`: `events` (id, title, start/end UTC, attendees, status, agent_tag,
created_at). Audit: `traces/<run_id>.jsonl` + `<run_id>.context.json` + `traces/index.jsonl`.

## 8. Architectural decisions

**Documented** (plan/README/AGENT/SAFETY): mock-first offline; single gateway; strict schemas; kill
switch; hash-chained audit; no destructive tools; allow only verified reschedules of
MeetingPilot-owned events; defer cancellation/foreign-event changes; 15-minute grid; cassette replay.

**Owner policy:** `config/owner_policy.yaml` is strict, versioned YAML. The owner can disable
automatic booking, restrict sender/attendee domains, set attendee and duration ceilings, require
specific senders to defer, and disable holding replies. The decision layer selects deferral, while
P5 repeats booking checks at the gateway boundary.

**Timers and digest:** follow-up work is persisted in SQLite so it survives process restarts.
The watcher or dashboard worker runs due jobs; new mail cancels a pending sender nudge. A single
nudge is sent after 24 hours for an unanswered proposal/clarification, booked meetings receive a
reminder at most 24 hours ahead, and a notes/action-items follow-up is filed at meeting end. The
daily digest is scheduled at 17:00 in the owner's timezone and can only be sent to the configured
owner address. Scheduler-only tools are unavailable to the Reader, planner, and normal Act stage.

**Preference memory:** only an explicit first-person duration preference from a screened sender in
both the allowed and auto-book domain sets is learned. Values must be in the configured duration
allowlist and at or below the owner-policy cap. A later meeting request can inherit that value only
when its body contains no explicit duration mention; the regular validator, decision ladder, P5,
and post-book verification still run. Suspicious mail is stopped before memory reads or writes.

**Inferred from code** (rationale not written down at the time):

- stdlib SQLite/argparse/imaplib instead of aiosqlite/typer: fewer dependencies, synchronous
  storage is fast enough at this scale.
- Quarantine moved to the screen stage (score ≥0.5) so no tool — including free/busy — runs for
  injected mail.
- Scheduler falls back to the next 5 working days when the exact window is fully booked, so a
  conflict produces PROPOSE instead of a dead end.
- CalDAV client is intentionally minimal (REPORT/PUT/GET, no discovery): enough for Radicale and
  predictable in tests.
- Mailpit adapter reads via REST because Mailpit has no IMAP server (verified upstream).

**Unknown**: why the plan's Section 12 was never supplied; why specific penalty weights
(`day_meetings * -1.0`, back-to-back `-2.0`) were chosen — they are tuned heuristics, not documented.

## 9. Known limitations

See `PROJECT_STATUS.md` for severity and reproduction. Headlines:

- CalDAV expands DAILY/WEEKLY/MONTHLY/YEARLY recurrences with `INTERVAL`, `COUNT`, `UNTIL`, `BYDAY`
  and `EXDATE` for free/busy; `BYSETPOS`/`BYMONTHDAY` are unsupported and `list_events` shows the
  series once. `TZID` and `DURATION` are decoded for single events.
- Dashboard reads the active mail/calendar providers for inbox/drafts/calendar; Outbox remains the
  adapters' local `.eml` send mirror. Phase 8 was manually checked in a local mock browser; there is
  no automated browser-level test.
- Scheduled delivery and kill cancellation have been verified only with mock/local adapters.
  Real-provider delivery/abort behavior, long-running watcher behavior, and dashboard browser
  interaction remain unverified.
- No multi-process supervisor; `.kill`/`KILL` sentinels allow active processes to observe a halt,
  but provider-side effects already committed before cancellation cannot be reversed.
- Live LLM and real IMAP are tested against stubs/fakes, not against real external services
  (CalDAV and Mailpit were verified against real containers).
- The 21-scenario evaluation uses only synthetic payloads and local mocks. Its completion and
  correctness rates are test-set measurements, not generalization or real-provider results.
- Sender preference memory is deliberately limited to one explicit duration per sender; it is not
  a general profile, and the sender address remains in the local SQLite database until removed.
- Event cancellation is always deferred. Rescheduling is limited to confirmed MeetingPilot-owned
  events and uses conflict rechecks, read-back, and a rollback attempt; other events are never changed.

# MeetingPilot — AI Agent Handoff

> **Purpose:** A one-stop briefing for a coding agent, reviewer, teammate, or judge who needs to
> understand what this repository builds, why it is designed this way, how it handles difficult
> cases, and how to run the product. Read this before proposing or making changes.
>
> **Project:** Hackathon Raptors · Agentware 2026 · Track T1 (Inbox & Calendar)
> **Product:** MeetingPilot — an offline-first meeting-scheduling agent.

## 1. Executive summary

MeetingPilot turns a meeting-request email into a safe scheduling outcome:

```text
email → screen and understand → check availability → decide → book or propose or ask for help
      → reply and file follow-up → verify and record an auditable run
```

The project is intentionally not “an LLM with access to email and calendar tools.” A model may
extract structured intent from sanitized email text, but deterministic Python validates the intent,
chooses dates and slots, decides what to do, and executes any side effect through a policy gateway.
When uncertainty or a policy block prevents the requested action, it uses an allowed lower-risk
alternative or records a deferred owner-attention item; suspicious messages are quarantined without
a reply.

The result is a working hackathon MVP with:

- A complete, repeatable offline demo using mock mail, mock calendar, and recorded LLM cassettes.
- A ten-stage processing pipeline with booking, proposal, clarification, deferral, quarantine,
  and filing outcomes.
- A live browser dashboard for pipeline events, policy decisions, deferred items, and calendar/mail
  state.
- Persisted triage records, sender nudges, meeting reminders, post-meeting action-item records, and
  an owner-only daily digest while the watcher or dashboard worker is active.
- Multi-turn proposal confirmation and carefully verified rescheduling of MeetingPilot-owned
  events; foreign events and cancellations are never changed automatically.
- A kill switch and an append-only, hash-chained audit trail.
- Optional adapters for Mailpit, IMAP/SMTP, and CalDAV.

**It is a demonstrable MVP, not production-ready or multi-tenant software.** The offline path is the
recommended starting point for development and judging.

## 2. Product behavior

### Input and outcomes

The input is a meeting-related email. Depending on its content, risk, and calendar availability,
MeetingPilot may:

| Outcome | Meaning |
|---|---|
| `BOOK` | The request is clear and allowed; find a free slot, book it, and reply. |
| `PROPOSE` | The requested time is unavailable; offer available alternatives. |
| `CLARIFY` | The date, time, timezone, or intent is ambiguous; ask a focused question. |
| `DEFER` / `DEFERRED` | No safe automatic completion is available; record owner attention and use a safe holding reply only when policy allows. |
| `QUARANTINE` | The message is malformed, suspicious, spoofed, or injection-like; take no actions. |
| `FILE` / `SKIPPED` | It is not a meeting request or should otherwise be filed without scheduling. |

These are decisions, not promises that every provider interaction will succeed. Errors and blocked
operations are surfaced in the run and handled fail-closed.

### How an operator sees it

The dashboard at `http://127.0.0.1:8000` presents:

- Current mode and provider status, kill-switch state, run count, estimated time saved, and cost.
- A ten-stage pipeline stepper and live policy-decision cards with rationale and rule IDs.
- An informational deferred-items list for owner attention; it does not approve or execute actions.
- Today's triage counts and sanitized scheduled-job status, plus inbox, outbox, drafts, and calendar
  inspectors; the calendar groups busy, tentative, confirmed, and rolled-back states by week.
- Thread cards with lifecycle status and local persona presets for synthetic incoming mail. The API
  refuses simulation unless mock mail/calendar, cassette/stub Reader, and no planner are configured;
  live mail arrives through the configured watcher.
- Audit-backed autonomy metrics, a human-action counter, and a rolling ten-second event window.
- Kill and acknowledged-resume controls.

The UI is a single static HTML page with vanilla JavaScript; there is no frontend build system.
For multi-turn local integration scenarios, run `uv run meetingpilot simulate-counterparties`;
only fully local model/mail/calendar configurations are accepted.

## 3. Architecture at a glance

```text
CLI simulation ─┐
Dashboard test ──┼──► Orchestrator: fixed, deterministic ten-stage workflow
Mailbox watcher ─┘                    │
                                      ├──► Reader LLM (sanitized text, zero tools)
                                      ├──► Scheduler / validators (Python)
                                      └──► ActionRequest → PolicyGateway → provider adapter
                                                     │
Watcher / dashboard worker ──► persisted job scheduler ┘
Every event ───────────────────────────────────────────► SQLite + hash-chained JSONL + dashboard SSE
```

The high-level data path is:

```text
EmailEnvelope → MeetingIntent → SlotCandidate → Decision → ActionRequest
              → PolicyDecision → provider result → RunEvent
```

Important implementation boundaries:

- `src/meetingpilot/orchestrator.py` owns the workflow and decision sequencing.
- `src/meetingpilot/pipeline/` contains ingestion, prefiltering, screening, LLM reading,
  validation, scheduling, and reply composition.
- `src/meetingpilot/policy_gateway.py` is the authorization and execution boundary for actions.
- `src/meetingpilot/adapters/` implements provider interfaces; provider-specific behavior belongs
  here, not in the orchestrator.
- `src/meetingpilot/event_bus.py` records state and events and supports the audit chain and live
  subscribers.
- `src/meetingpilot/server.py` and `static/index.html` implement the local monitor.
- `tests/` contains behavior, safety, adapter, concurrency, recurrence, and adversarial tests.

For code-level detail and diagrams, see [ARCHITECTURE.md](./ARCHITECTURE.md). For exact safety
invariants and tool rules, see [AGENT.md](./AGENT.md) and [SAFETY.md](./SAFETY.md).

## 4. Decisions and rationale

| Decision | Why it was chosen |
|---|---|
| **Offline/mock-first defaults** (`MOCK_MODE=1`, `LLM_MODE=cassette`) | Judges and developers can run the complete workflow without credentials, network access, or a real mailbox/calendar. |
| **Fixed Python orchestration instead of an autonomous agent framework** | The workflow is known and safety-sensitive. A deterministic state machine is easier to inspect, test, replay, and constrain than model-selected tools or plans. |
| **Optional bounded planner** | Anthropic can only inspect one candidate interval through the gateway and select the fixed action or a safer downgrade; errors and budget limits fall back to deterministic decisions. |
| **LLM proposes; code disposes** | The model extracts typed intent only. Python owns validation, time math, policy decisions, scheduling, and side effects. |
| **Reader has zero tools and sees sanitized text only** | Untrusted email must not grant the model a path to send mail, change a calendar, or access unrelated data. |
| **One policy gateway for every effect** | A single point can enforce allowlists, stage scope, argument schemas, budgets, idempotency, send/book guards, and audit events consistently. |
| **Fail closed with a decision ladder** | Ambiguity, provider failure, invalid model output, or policy denial leads to a lower-risk alternative or deferral; suspicious input is quarantined without a reply. |
| **Only expose free/busy to scheduling** | The scheduler needs availability, not event titles or attendee details; this limits unnecessary data exposure. |
| **No destructive tools** | Delete, forward, edit-others, payment, filesystem-delete, and shell-execution operations are not registered capabilities. |
| **Two-phase booking plus verification** | Place an agent-owned tentative hold, re-check availability, confirm, then read the result back. If verification fails, compensate by cancelling only the agent’s own event. |
| **Autonomous decision ladder** | Preserve safe automation while routing unresolved, risky, or blocked work to a durable owner-attention digest item; never retry the same policy-blocked action unchanged. |
| **Validated owner policy** | Let the owner bound automatic booking by sender domains, sender exceptions, attendee count, duration, and holding-reply preference; enforce limits again at P5. |
| **Cassette replay and hash-chained traces** | Offline runs are reproducible; operators can inspect decisions and detect audit-file tampering. |
| **Stream live model output with bounded transport retries** | Avoid buffering full provider responses before parsing while keeping transient failures bounded; schema repair remains a distinct, single follow-up request. |
| **Small stack and static dashboard** | Python, SQLite, JSONL, FastAPI/SSE, and one HTML page keep setup and judging friction low. |
| **Single owner and one workflow** | A narrow, finished workflow is more credible and testable than claiming broad personal-assistant capabilities. |

These choices prioritize safety, evidence, and a working demo over broad autonomy, scale, and
integrations.

## 5. How the system approaches difficult problems

The project treats failure modes as first-class product behavior:

| Problem | Approach |
|---|---|
| Prompt injection or hidden instructions | Normalize and sanitize email input; screen before the LLM; quarantine high-risk messages before model or action calls. |
| Spoofed sender or suspicious headers | Screen before Reader/provider calls; quarantine without replying rather than trust the body’s claims. |
| Unreliable model output | Request strict schema-valid structured data; allow a single repair attempt; defer if output remains invalid. |
| Ambiguous dates, timezone, or DST transitions | Validate bounds and local-time ambiguity in code; ask for clarification instead of silently choosing an interpretation. |
| Calendar conflicts | Compute candidate slots deterministically from preferences and free/busy data; offer alternatives if the requested slot is busy. |
| Concurrent booking race | Use a tentative hold and re-check availability before confirmation; cancel the agent’s own hold and retry a bounded number of times when needed. |
| Provider timeout, rate limit, or server error | Retry with bounded backoff; after retries, block/fail closed and defer instead of repeating the same blocked action. |
| Accidental duplicate delivery/action | Deduplicate Message-IDs and use gateway idempotency keys so retries do not repeat effects. |
| Unsafe send or booking | Enforce recipient/thread/output constraints for sends and owner/time/attendee/overlap constraints for bookings at the gateway. |
| Suspicious or unsupported request | Defer with a safe holding reply only when policy allows, or quarantine; do not broaden capabilities to “make it work.” |
| Kill during a run | Observe `.kill`/`KILL`, API, or CLI halt; cancel active jobs/provider I/O, clean up only tracked tentative holds and local drafts, report cleanup/side-effect outcomes, and require explicit acknowledged resume. |
| Post-booking mismatch | Read back and verify the booking; compensate by cancelling only the event created by the agent and record the result. |
| Auditability | Emit decisions and tool outcomes; persist SQLite state and hash-chained JSONL traces; provide explain/replay/verify commands. |
| Follow-up timing | Persist one 24-hour nudge, booked-meeting reminder, meeting-end action-item record, and 17:00 owner-time digest; gateway checks job/thread/recipient and owner-only digest boundaries. |

### Required approach for future code changes

When working in this repository, an AI agent should:

1. Read this document, [AGENT.md](./AGENT.md), the relevant code, and focused tests before editing.
2. Keep all provider effects behind `PolicyGateway`; do not call adapters directly from the
   orchestrator or add capabilities casually.
3. Treat email, model output, provider responses, and stored traces as untrusted input.
4. Prefer deterministic, typed, testable logic. Make uncertainty explicit and preserve
   fail-closed behavior.
5. Add a focused regression test for behavior changes, especially around dates/DST, privacy,
   authorization, retries, idempotency, and concurrent state.
6. Run the smallest relevant test first; use `uv run pytest` for the full suite when practical and
   `make demo` to protect the offline end-to-end experience.
7. Update directly related docs and be precise about what was tested versus what remains unverified.
8. Never put real credentials, personal mail, or private calendar data in source, fixtures, or
   committed traces.

## 6. Running and observing the product

### Prerequisites and setup

Python 3.11+ and `uv` are required. Docker is needed only for optional local real-provider services.
From the repository root:

```bash
uv sync --extra dev
```

No `.env` file or API key is required for the default offline workflow. If local configuration is
desired, start from `.env.example`; do not commit real secrets.

Owner-controlled autonomy is configured in `config/owner_policy.yaml`. Unknown fields and invalid
values fail startup rather than silently reverting to defaults.

### Run the complete offline demonstration

```bash
make demo
```

This seeds the mock world and runs the seven sample emails. Expect a mix of booked, proposed,
quarantined, deferred, and skipped outcomes, followed by audit-chain verification. Demo data is
written under ignored local runtime paths such as `sandbox/` and `traces/`.

### Start the dashboard and trigger a request

In one terminal:

```bash
make serve
```

Open `http://127.0.0.1:8000`. Use **Samples → Run** for a known scenario, or use **Simulate incoming
mail** to test a custom email. Live mailbox intake comes from the configured watcher. Watch the live
feed for stage, decision, policy, and tool events; inspect triage counts, scheduled jobs, deferred
owner-attention items, outbox, and calendar to see the result.

The watcher and dashboard worker also process persisted due jobs. Mock tests cover scheduling and
gateway authorization; no live recipient or real-provider reminder/digest delivery has been tested.

For a one-off terminal trigger instead:

```bash
uv run meetingpilot inject \
  --from dana@company.com \
  --subject "Meeting request" \
  --text "Can we meet tomorrow at 15:00 IST for 30 minutes?"
```

The scheduling result depends on the configured preferences, cassette, and current seeded calendar.
For a predictable demonstration, run `make demo` or use the dashboard sample buttons.

### Tests and audit commands

```bash
uv run python -m pytest
uv run python scripts/smoke_live_llm.py
uv run meetingpilot verify-chain
uv run meetingpilot explain RUN_ID
uv run meetingpilot replay RUN_ID
```

`make test` is the Makefile wrapper for the test suite. Check `uv run meetingpilot --help` for the
current CLI command list. If the pytest console launcher in a relocated virtual environment cannot
be spawned, use `uv run python -m pytest` as above.

The local live-LLM smoke uses an SSE-speaking HTTP stub on `127.0.0.1`, synthetic email, and mock
mail/calendar adapters. It exercises streaming, parsing, the complete orchestration path, and trace
verification. It **does not** contact or validate an external model provider. Live mode retries
transient transport/timeouts and HTTP 408/429/5xx twice after the initial attempt (250 ms, then
500 ms); permanent HTTP errors are not retried. Invalid JSON/schema gets one separate repair
request, itself bounded by the transient retry policy.

### Optional real local providers

Mailpit, IMAP/SMTP, and CalDAV are opt-in. The README documents the Mailpit + Radicale Compose setup
and provider environment variables. Do not switch a demo to a real provider unless the operator
explicitly intends to use that mailbox/calendar. Live LLM mode also sends sanitized email text to a
third-party endpoint; it is not required for the offline demo and has not been validated against a
real model service in this repository.

## 7. Current scope and known limits

- One owner and one calendar; no multi-user, shared mailbox, or delegation model.
- Gmail and Google Calendar OAuth are not implemented.
- Requests to cancel or edit events not created by MeetingPilot are deferred by design.
- Multi-party external invites are not auto-confirmed.
- Non-`.ics` attachments are ignored; attachment content is not generally parsed.
- CalDAV recurrence expansion supports common `RRULE`/`EXDATE` cases for free/busy, but not every
  iCalendar recurrence feature (including `BYSETPOS`/`BYMONTHDAY`); the dashboard lists a series as
  one row.
- Real external LLM behavior and a real IMAP server are not fully verified by the repository’s
  offline tests.
- This MVP is not a production deployment: assess authentication, TLS, persistence/migrations,
  operational monitoring, multi-user isolation, and provider-specific risks before exposing it
  beyond a local demo.
- Documentation and source can drift. Confirm current behavior in code and tests before relying on
  an old line number, test count, or status statement.

## 8. Repository map and further reading

| Resource | Use it for |
|---|---|
| [README.md](./README.md) | Quick start, demo, dashboard, providers, and user-facing limitations. |
| [AGENT.md](./AGENT.md) | Non-negotiable workflow invariants, stages, tools, and failure handling. |
| [SAFETY.md](./SAFETY.md) | Safety mechanisms and their tests/evidence. |
| [ARCHITECTURE.md](./ARCHITECTURE.md) | Detailed system design and Mermaid diagrams. |
| [DEVELOPMENT_GUIDE.md](./DEVELOPMENT_GUIDE.md) | Development setup, commands, provider setup, and testing. |
| [PROJECT_OVERVIEW.md](./PROJECT_OVERVIEW.md) | Technology and component overview. |
| [PROJECT_STATUS.md](./PROJECT_STATUS.md) | Feature status, known gaps, and roadmap; verify claims against code. |
| [FAILURES.md](./FAILURES.md) | Near-miss log: observed failures, resolution, and remaining uncertainty. |
| `src/meetingpilot/orchestrator.py` | End-to-end workflow and decision/action sequencing. |
| `src/meetingpilot/policy_gateway.py` | Tool registry, policy checks, retries, budgets, and execution boundary. |
| `src/meetingpilot/event_bus.py` | State, event recording, audit chain, and subscribers. |
| `src/meetingpilot/server.py` and `static/index.html` | Dashboard API and interface. |
| `tests/` | Executable behavior and safety evidence. |

## 9. Copy/paste brief for another AI agent

> You are helping with MeetingPilot, a safety-focused, offline-first meeting scheduling agent.
> Before changing code, read `AGENT_HANDOFF.md`, `AGENT.md`, `FAILURES.md`, the relevant source, and
> its tests.
> Preserve these invariants: the Reader LLM has zero tools and only produces strict structured
> intent; deterministic code owns scheduling and decisions; every side effect goes through
> `PolicyGateway`; uncertain or blocked work fails closed; the kill switch, audit trail,
> idempotency, autonomous decision ladder, and deferred-item durability must remain intact. Do not add destructive capabilities or
> bypass the gateway. Prefer a focused regression test, run the relevant tests and `make demo` when
> applicable, update directly related docs and decision notes, and record bugs/near misses in
> `FAILURES.md`. Clearly label unverified behavior and never add credentials or private
> email/calendar data to the repository.

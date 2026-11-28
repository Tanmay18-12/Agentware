# MeetingPilot — Project Status

> Audit date: **2026-11-28**. Specified Phases 1–9 are implemented and tested locally; each phase
> and the Phase 7 cancellation-coverage follow-up are committed separately.
> Test counts and verification details are recorded in the phase entries below.
> Companion documents: [`PROJECT_OVERVIEW.md`](PROJECT_OVERVIEW.md),
> [`DEVELOPMENT_GUIDE.md`](DEVELOPMENT_GUIDE.md).

## 1. Development stage

Functional, submission-ready **hackathon MVP** for Track T1, with a working offline demo, four safety
bonuses, a 32-case Trap Pack, and opt-in real providers (Mailpit verified, CalDAV verified, IMAP
tested against a fake). It is **not** production software (single process, SQLite, no per-user
authentication/TLS, single owner).

Repository state: branch `remove-internal-planning-docs` tracks `origin/main`; phase work and
roadmap improvements are kept in separate local commits.
CI lives in
`.github/workflows/test.yml` (pytest on Python 3.11 and 3.13).

## 2. Feature status

| Feature | Status | Files | Evidence / gap |
|---|---|---|---|
| Ingest (.eml/.json, HTML→text, hidden text, dedupe) | COMPLETE | `pipeline/ingest.py` | trap pack, dedupe test, demo |
| Prefilter (loops/bulk/no-reply/self/blocked/rate) | COMPLETE | `pipeline/prefilter.py` | demo SKIPPED case, trap pack |
| Injection/spoof screening before tools | COMPLETE | `pipeline/screen.py` | trap pack QUARANTINE cases (0 tool calls) |
| Reader: stub + cassette | COMPLETE | `pipeline/reader_llm.py` | 97-test suite, demo |
| Reader: live OpenAI-compatible | IMPLEMENTED, streamed and tested vs loopback stub | `pipeline/reader_llm.py`, `tests/test_reader_live.py`, `scripts/smoke_live_llm.py` | bounded transient retries + one schema repair; real external provider **unverified** |
| Validator (bounds, past, horizon, DST gap) | COMPLETE | `pipeline/validator.py` | scheduler/validator tests |
| Scheduler (phrases, grid, buffers, protected blocks, scoring) | COMPLETE | `pipeline/scheduler.py` | DST tests, demo, real conflict run |
| Decision matrix (BOOK/PROPOSE/CLARIFY/DEFER/FILE/QUARANTINE) | COMPLETE | `orchestrator.py` | full suite + demo + Trap Pack pass |
| Two-phase booking + race re-check | COMPLETE | `orchestrator.py:476-594` | `test_two_phase_hold_recheck_gates_a_race` |
| Post-commit verification/compensation | IMPLEMENTED, indirect coverage | `orchestrator.py:768` | no dedicated test for COMPENSATED |
| Deferred owner-attention items; no approval queue or endpoints | COMPLETE | `orchestrator.py`, `server.py`, `event_bus.py` | durable digest state; full suite covers deferral and removed routes |
| Strict owner policy | COMPLETE | `config.py`, `config/owner_policy.yaml`, `policy_gateway.py` | startup validation, decision-layer fallback, and P5 boundary tests |
| Bounded planner with deterministic fallback | COMPLETE | `planner.py`, `orchestrator.py`, `policy_gateway.py` | optional Anthropic protocol, one read-only tool, strict action downgrade, cost/timeout limits |
| Inbox triage categories and persisted counts | COMPLETE | `pipeline/triage.py`, `event_bus.py`, `orchestrator.py` | category/action tests; dashboard state counts; suspicious mail remains zero-tool quarantine |
| Persisted sender nudges, meeting reminders, wrap-up, daily digest | COMPLETE | `job_scheduler.py`, `event_bus.py`, `policy_gateway.py` | mock scheduler tests cover claiming, cancellation, reminder, wrap-up, owner-only digest; live delivery unverified |
| Multi-turn thread lifecycle | COMPLETE | `orchestrator.py`, `event_bus.py` | proposal confirmation, sender-bound continuation, one nudge/close, and status migration covered by `tests/test_thread_lifecycle.py` and scheduler tests |
| MeetingPilot-owned event rescheduling | COMPLETE | `orchestrator.py`, `policy_gateway.py` | in-place move with ownership check, fresh conflict check, read-back and rollback; foreign events are never changed |
| Kill switch | COMPLETE | `kill_switch.py`, `policy_gateway.py`, `orchestrator.py`, `server.py` | Sentinel/API/CLI halt, task and provider-I/O cancellation, hold/draft cleanup, report and SSE; Reader, SMTP, CalDAV, digest, and concurrent-job cancellation regressions |
| Audit chain + replay + explain | COMPLETE | `event_bus.py:310-430`, `cli.py:245-319` | replay/tamper tests |
| Dashboard (SSE, policy feed, week calendar, threaded inbox, local personas, KILL) | COMPLETE; token auth supported | `server.py`, `static/index.html` | Sanitized audit rationale/rules, persisted thread statuses, audit-backed autonomy metrics, rolling event window; injection is server-gated to fully local mock mode |
| Counterparty scenarios | COMPLETE; deterministic local personas | `counterparty_simulator.py`, `counterparties.py`, `cli.py` | Three multi-turn conversations pass through local JSON mail and the regular pipeline; no separate model endpoint or real recipient |
| Mock mail/calendar adapters | COMPLETE | `adapters/mock_*.py` | demo + tests |
| Mailpit adapter | COMPLETE (verified real) | `adapters/mailpit_mail.py` | read + SMTP reply + PROPOSE confirmed against Mailpit v1.34.0 |
| IMAP/SMTP adapter | IMPLEMENTED BUT UNVERIFIED (real server) | `adapters/imap_mail.py`, `smtp_mail.py` | fake IMAP/SMTP transport tests only |
| CalDAV adapter | COMPLETE (verified real) | `adapters/caldav_calendar.py` | Radicale hold/confirm/cancel/freebusy + PROPOSE; foreign `TZID`/`DURATION` decoded; `RRULE`/`EXDATE` expanded for free/busy; failed collections are re-probed |
| Fault injection + fail-closed retries | COMPLETE | `adapters/fault_injector.py`, `policy_gateway.py:230-300` | 429/503/malformed/partial tests |
| Real-provider `watch` loop | IMAP cursor implemented; full loop unverified | `cli.py`, `adapters/imap_mail.py` | focused UID paging/reset and SQLite persistence tests; no real server loop yet |
| Trap Pack | COMPLETE | `tests/trap_pack/` | 32/32 pass, report regenerated |
| Gmail / Google Calendar OAuth | NOT IMPLEMENTED | — | plan COULD; use IMAP/CalDAV |
| Event changes | PARTIAL | `orchestrator.py` | safe reschedule only for a confirmed MeetingPilot-owned event; cancellation and non-owned-event changes are deferred |
| Attachment parsing (.ics invites) | NOT IMPLEMENTED | `pipeline/ingest.py` | non-`.ics` ignored |
| Multi-user / shared calendars | NOT IMPLEMENTED | — | single owner |
| Recurring events (`RRULE`/`EXDATE`) | IMPLEMENTED for free/busy | `caldav_calendar.py` | DAILY/WEEKLY/MONTHLY/YEARLY with `INTERVAL`/`COUNT`/`UNTIL`/`BYDAY` + `EXDATE`; `BYSETPOS`/`BYMONTHDAY` unsupported; `list_events` lists the series once |

## 3. Known bugs and risks

### CRITICAL

None found in the mock path or in the verified real-provider paths.

### HIGH

**BUG-01 — FIXED 2026-11-27: CalDAV parsed `DTSTART;TZID=...` (and any non-UTC local time) as UTC.**
The codec now parses property parameters, resolves IANA/path-prefixed/Windows TZIDs through
`zoneinfo`, falls back to the first `VTIMEZONE` `TZOFFSETTO` for unknown ids, honours `DURATION`
when `DTEND` is absent, treats `VALUE=DATE` as an all-day event, and unfolds folded lines
(`caldav_calendar.py`, codec section). Regression tests: `test_parse_ics_honours_tzid_duration_and_folding`,
`test_parse_ics_uses_vtimezone_offset_for_unknown_tzid`, and the socket-level
`test_caldav_freebusy_respects_foreign_tzid_event`. Also verified against a real Radicale
container: a foreign `DTSTART;TZID=Asia/Kolkata:20261130T100000` + `DURATION:PT30M` event shows
04:30–05:00Z in free/busy (previously 10:00–10:30Z).

**RISK-01 — MITIGATED 2026-11-28: token auth for every control endpoint.**
`server.py` exposes `/api/inject` and `/api/kill`, so every `/api/*` request and the
`/events` stream now require `DASHBOARD_TOKEN` when one is configured (`X-Dashboard-Token`,
`Authorization: Bearer …`, or `?token=` for SSE), compared with `hmac.compare_digest`. A non-loopback
`HOST` with no token fails closed (HTTP 503) and `meetingpilot serve` refuses to start; the dashboard
page forwards the token from `?token=`. Still open before staging: TLS and per-user identity.
Tests: `tests/test_server.py`.

### MEDIUM

**BUG-02 — FIXED 2026-11-27: PROPOSE ignored same-day later slots when the exact request conflicted.**
When the requested window has no candidate, `compute_slots` now searches the remainder of the
requested day first (from the requested start to the end of working hours), ranks it, and only then
appends following working days — so a busy 10:00 no longer pushes the proposal to tomorrow.
Ranking still applies the back-to-back penalty, so 10:45 can outrank 10:30 next to a 10:30 meeting.
Regression tests: `test_conflict_offers_same_day_later_slots_first` and the full-run
`test_conflict_run_proposes_same_day_slots`. Verified against real Radicale: a busy 10:00–10:30 IST
event yields proposals at 10:45, 11:00 and 11:15 IST on the same day (previously the next day).

**BUG-03 — FIXED 2026-11-27: fall-back DST ambiguity could be booked instead of clarified.**
`validate_intent` now sets `hard_fail` for ambiguous local timestamps (stage 5 → CLARIFY), and
`resolve_windows` reports ambiguous phrase-resolved starts; stage 6 (`orchestrator._run_stages`)
turns that into `NEEDS_CLARIFICATION` and asks the requester for an explicit UTC offset before any
booking tool runs. Regression tests: `test_fall_back_iso_timestamp_is_a_hard_fail`,
`test_fall_back_phrase_is_surfaced_as_an_issue`, and the end-to-end
`test_ambiguous_request_runs_clarify_instead_of_booking`.

**BUG-04 — FIXED 2026-11-27: the dashboard showed sandbox files instead of provider state.**
`_state` now awaits `mail.list_new("inbox"|"drafts")` and `calendar.list_events()` (normalized rows,
provider failures degrade to an empty list), reports `mail_provider`/`calendar_provider` in `mode`,
and the dashboard title/pill show them. Mailpit routes `drafts` to its local draft store instead of
listing inbox messages. Verified with a real Mailpit container: `/api/state` listed the delivered
mail (subject/from/size) rather than `sandbox/inbox` files. Tests: `tests/test_server.py`.
Outbox remains the sandbox `*.eml` mirror, which is the adapters' genuine sent copy for every
provider.

**RISK-02 — Some blocking work remains inside async endpoints.**
The mock calendar uses synchronous SQLite in `list_events`, and `_outbox` scans files; with many
concurrent clients this can block the event loop. Local-only today.

### LOW

| ID | Finding | Location |
|---|---|---|
| BUG-05 | FIXED 2026-11-28: a rate-limited sender recorded an extra hit per dropped message, extending its own block; only accepted mail is counted now | `pipeline/prefilter.py`, `tests/test_prefilter.py` |
| BUG-06 | FIXED 2026-11-28: invalid `MAIL_PROVIDER`/`CALENDAR_PROVIDER` exits 2 with a one-line message instead of a traceback | `cli.py` `main` |
| BUG-07 | FIXED 2026-11-28: Mailpit `read()` reports the RFC 5322 `Message-ID` parsed from the raw message (falling back to the handle), matching the IMAP adapter so dedupe keys stay provider-independent | `adapters/mailpit_mail.py`, `tests/test_adapter_regressions.py` |
| BUG-08 | FIXED 2026-11-28: a 409/410/5xx response now clears `_ready`, so the next call re-runs `MKCALENDAR` instead of failing until process restart | `adapters/caldav_calendar.py`, `tests/test_adapter_regressions.py` |
| BUG-09 | FIXED 2026-11-28: `EventBus.emit` now allocates `seq`, reads `prev_hash`, inserts and appends under one lock, so concurrent emits cannot collide on `(run_id, seq)` or fork the chain; the index hash is chained under the same lock. Test: `tests/test_event_bus_concurrency.py` (40 threads, fails on the old code) | `event_bus.py` `emit` |
| BUG-10 | A new `httpx.AsyncClient` is created per request (no pooling) | `caldav_calendar.py:200-208`, `mailpit_mail.py:36-47` |
| BUG-11 | FIXED 2026-11-28: `AGENT.md` test count (68 → 116) and both docs' `file:line` references recomputed against the current tree; `SAFETY.md`'s corrupted OutputGuard sentence repaired | `AGENT.md`, `SAFETY.md` |
| BUG-12 | FIXED 2026-11-28: stray `[TEMPLATE]` line removed; `.env.example` documents `DASHBOARD_TOKEN` | `.env.example` |
| BUG-13 | FIXED 2026-11-28: module-level `TemporaryDirectory` cleans the shared gateway world at exit | `tests/test_policy_gateway.py` |
| BUG-14 | FIXED 2026-11-28: `MockCalendar.confirm_event` persists the passed `agent_tag` (protocol parity with CalDAV) | `adapters/mock_calendar.py` |
| BUG-15 | Live-reader cost is a hardcoded `$0.15 / 1M tokens` estimate, not model pricing | `pipeline/reader_llm.py:176` |

### INFORMATIONAL

- `opentelemetry-api` and other packages in `uv pip list` are transitive (FastAPI), not direct project
  dependencies; nothing is imported but missing from `pyproject.toml`.
- No `TODO`/`FIXME` markers exist in `src/`, `tests/`, `scripts/` or `static/`.

## 4. Technical debt

1. **CalDAV scope is a subset of the protocol** (no discovery, no per-observance VTIMEZONE selection).
   Single events from other clients are decoded correctly, and DAILY/WEEKLY/MONTHLY/YEARLY series with
   `INTERVAL`/`COUNT`/`UNTIL`/`BYDAY`/`EXDATE` now expand; `BYSETPOS`/`BYMONTHDAY` are still ignored.
2. **Two adapters duplicate local-fallback behaviour** (`MailpitMail` delegates drafts/labels/
   follow-ups to `MockMail`); acceptable but worth documenting as intentional.
3. *(Done 2026-11-28: structured JSON application logs include run/step IDs and outcome metadata; raw mail/provider payloads are not logged. The JSONL audit remains authoritative.)*
4. **No migrations** — `StateStore._migrate` only does `CREATE TABLE IF NOT EXISTS`; schema changes
   require deleting `sandbox/meetingpilot.db`.
5. **Provider cancellation is best-effort** — `.kill`/`KILL` sentinels reach active processes and
   adapters close registered I/O, but a provider may already have committed a remote effect before
   its connection is closed. Such completions are reported; they cannot be undone generically.
6. **Single-run concurrency semantics** — the orchestrator serialises stages per run; the store/bus
   are not designed for many concurrent runs in one process.
7. **Test coverage gaps** (see §5) — real IMAP/LLM, automated browser tests, `RRULE` edge rules.
8. **Docs drift** — `AGENT.md`/`SAFETY.md` line numbers and test counts predate the adapter work.

## 5. Test coverage

Current: **200 tests, all passing** (specified Phase 8 full run). Coverage spans the
policy gateway and property checks, scheduling/DST, kill switch, replay/audit, live Reader streaming,
real-adapter protocol stubs, deferred decisions, owner policy, dashboard API, prefiltering,
concurrency, the 32-case Trap Pack, CalDAV recurrence, adapter regressions, IMAP cursor
paging/persistence, bounded planner/tool fallback, and multi-turn thread/reschedule behavior.

Missing coverage, in priority order:

- CalDAV `BYSETPOS`/`BYMONTHDAY` rules (the common shapes are covered by `tests/test_caldav_recurrence.py`).
- Automated dashboard browser/SSE-disconnect tests and simulation failure UI paths; Phase 8 was
  manually checked in a local mock browser.
- Real IMAP server (Dovecot/GreenMail) integration.
- Real LLM provider request/response.
- Kill switch abort behavior against real provider servers (mock callbacks and protocol stubs only).
- Post-commit `COMPENSATED` path.
- Concurrency: two runs in parallel sharing the store.

## 6. Architectural decisions and rationale

| Decision | Evidence | Rationale status |
|---|---|---|
| Mock-first offline default | `config.Settings`, README | documented in plan |
| Single PolicyGateway choke point | `policy_gateway.py`, `orchestrator._act` | documented |
| Reader LLM has zero tools, strict schema | `reader_llm.py`, `schemas.py` | documented |
| Quarantine before reader at score ≥ 0.5 | `orchestrator.py:252-268`, `screen.py:66` | inferred (moved during build) |
| Exact-window conflict → PROPOSE with next days | `scheduler.py:365-368` | inferred |
| Mailpit read via REST (no IMAP) | `mailpit_mail.py` | documented + upstream verified |
| Minimal CalDAV client | `caldav_calendar.py` | inferred (Radicale-first) |
| Keep mock providers as default; real opt-in | `.env.example`, `cli.build_*` | documented |
| Dashboard unauthenticated, loopback | `config.host`, `server.py` | inferred (local demo scope) |

Open decisions: whether CalDAV must support third-party client events (recommended yes); TLS and
per-user identity for non-loopback dashboard deployments; stable incremental cursor support for
Mailpit if its API can provide one.

## 7. Prioritized roadmap

### Priority 1 — must fix before showing real calendars

1. *(Done 2026-11-28: `DASHBOARD_TOKEN` gates every `/api/*` and `/events` request, and a non-loopback
   bind without a token fails closed — RISK-01.)* Still open: TLS for non-loopback deployments.

*(Done 2026-11-27: CalDAV `TZID`/`VTIMEZONE`/`DURATION` — BUG-01; DST fall-back CLARIFY — BUG-03,
both with regression tests.)*

### Priority 2 — finish existing work

2. **Update `AGENT.md` / `SAFETY.md`** line refs and test counts — BUG-11. Complexity: Low.

### Priority 3 — quality

3. *(Done 2026-11-28: structured JSON logging with run/step IDs; JSONL remains the audit source of truth.)*
4. *(Done 2026-11-28: atomic event sequence allocation — BUG-09.)* Optional connection/HTTP
   pooling (BUG-10) remains.
5. *(Done 2026-11-28: IMAP `watch` pages by UID/UIDVALIDITY and stores the last handled UID in SQLite; Mailpit still uses latest-message polling.)* Extend stable cursors to other providers if their APIs support them.
6. ICS attachment parsing (`RRULE`/`EXDATE` support landed 2026-11-28).
7. Clean up test temp dirs (BUG-13), `.env.example` (BUG-12).

### Priority 4 — future

8. Gmail/Google Calendar OAuth adapters (plan COULD), preference learning, multi-user calendars,
   reschedule/cancel of agent-created events with explicit safe policy.

## 8. Next five concrete tasks

1. Add dashboard authentication/token check before any non-loopback deployment (≈90 min).
2. *(Done 2026-11-28: dashboard API integration test covers inject → defer → deferred digest state.)* Add real browser automation if the project adopts a browser-test dependency.
3. Refresh `AGENT.md`/`SAFETY.md` references and test counts; record the Mailpit/CalDAV verification
   commands in the README (≈30 min).
4. Add real-IMAP (Dovecot) integration coverage; keep the fake transport as the fast path (≈90 min).
5. *(Done 2026-11-28: `RRULE`/`EXDATE` expansion for free/busy — `tests/test_caldav_recurrence.py`.)*

## 9. Things to remember before resuming

- `MOCK_MODE=1` + `LLM_MODE=cassette` is the default; `make demo` must always stay green and offline.
- `make demo` and `seed` intentionally refuse to run with real providers.
- The gateway is the only place side effects may happen — never add a provider call in the
  orchestrator.
- `tests/trap_pack_report.json` is rewritten by the test suite; regenerate after changes.
- Traces and `sandbox/` are gitignored; copy evidence before `make clean`.
- Docker volumes need `:z` on SELinux hosts (already fixed in `docker-compose.yml`).
- `PROJECT_OVERVIEW.md` and `DEVELOPMENT_GUIDE.md` are the source of truth for setup/architecture;
  keep them in sync with code changes.

## 10. Phase 1 update — streamed live Reader

**Change:** `LLM_MODE=live` now requests server-sent event streaming, assembles streamed content
before strict `MeetingIntent` validation, retries transient transport/timeouts and HTTP 408/429/5xx
at most twice (250 ms then 500 ms), and keeps one separate repair request for invalid JSON/schema.
Permanent HTTP errors fail closed without retry. Cassette remains the offline default.

**Decision:** keep the existing OpenAI-compatible HTTP client and zero-tool Reader boundary; do not
add an SDK dependency or contact an external service for the smoke test. The smoke uses a local
streaming stub, synthetic email, and mock providers; it runs the full orchestrator and verifies the
JSONL run/index chains.

**Verified:** `uv run python -m pytest -q` (**133 passed**), `make lint`, and
`uv run python scripts/smoke_live_llm.py` (local stub only). The 7-scenario `make demo` also passed
with all run chains and the index verified. The demo must not run against the default paths while
the dashboard is holding the same SQLite database open; the development guide now calls this out.

**Not verified:** behavior, streaming compatibility, retries, or token accounting against a real
external model endpoint. A full stream that is interrupted after partial content may incur provider
cost not represented in the successful response's usage report; the current local-cost estimate is
based on usage values received from completed model responses.

## 11. Phase 2 update — resumable IMAP watch

**Change:** IMAP watch now reads bounded UID pages, stores the last completed UID and mailbox
UIDVALIDITY in the existing SQLite state database, and resumes from that cursor after restart. A
changed UIDVALIDITY resets the cursor; UIDNEXT prevents a completed mailbox from repeating its last
UID. The cursor advances after a message is successfully run or explicitly classified as missing,
duplicate, or malformed. A provider fetch/run exception leaves the current page's unprocessed UID
available for the next poll.

**Decision:** keep cursor state in the existing local state database; do not mark IMAP messages read
or move/copy messages. The cursor is keyed by configured IMAP mailbox. Mailpit remains on latest-item
polling because its current adapter does not expose a stable incremental cursor.

**Verified:** focused IMAP adapter tests cover paging, empty pages, UIDVALIDITY reset, and SQLite
cursor persistence. Real Dovecot/GreenMail watch-loop behavior remains unverified.

## 12. Phase 3 update — structured operational logging

**Change:** CLI startup configures JSON logs using `LOG_LEVEL`; run start, stage boundaries, run
completion, fail-closed exceptions, and provider-watch outcomes include run/step context. The
formatter emits only approved metadata fields and messages; it never serializes arbitrary log-record
extras or email/provider payloads.

**Decision:** keep structured logs for operational diagnosis only. Hash-chained JSONL events remain
the durable audit/replay record; this change adds no new log files or dependency.

**Verified:** formatter schema/privacy tests and invalid-level validation; `make test` (**137
passed**), `make lint`, and the local live smoke. The smoke used a loopback model stub and mock
providers; no credentials or real providers were used.

## 13. Roadmap update — dashboard action-flow integration (pre-redesign)

**Change:** this earlier roadmap test covered an approval action flow. The specified Phase 2
redesign has since removed approval routes and controls; see Phase 14 below for current behavior.

**Decision:** use the repository's existing FastAPI `TestClient` without adding Playwright or a
browser dependency. Browser rendering and JavaScript event handling remain explicitly unverified.

**Historical verification:** the test above passed before approval routes were removed.

## 14. Specified Phase 2 update — autonomous decision ladder

**Change:** replaced `ESCALATE` and the approval workflow with `DEFER`/`DEFERRED`, durable owner
attention items, and a safe holding reply or local draft when policy permits. Removed approval API
routes and dashboard controls. Spoof signals now quarantine before Reader or provider calls.

**Decision:** a policy-denied action must not be retried unchanged. The system may choose a lower-risk
alternative; unresolved work is stored for the owner digest, not a blocking approval queue.
Existing local databases are not destructively migrated; any old `approvals` table is unused.

**Near miss:** two spoofed Reply-To inputs reached free/busy because their weighted score was below
the previous quarantine threshold. Screening now quarantines spoof flags before Reader/provider calls.
Details and residual risks are recorded in `FAILURES.md`.

**Verified:** 47 focused tests passed across deferred decisions, server API, kill switch, and Trap
Pack; the complete **139-test** suite passed; `make lint` passed; and an isolated offline demo
completed all seven scenarios, verified every run chain and the index, and produced two deferred
owner-attention items. No live credentials or external services were used.

## 15. Specified Phase 3 update — validated owner policy

**Change:** added strict, versioned `config/owner_policy.yaml` with explicit booking enablement,
trusted domains, always-defer senders, attendee/duration limits, and holding-reply preference.
`Settings.from_env` loads it from `OWNER_POLICY_PATH`; missing files, unknown keys, and invalid
values fail startup. The decision layer falls back to safe proposals when booking is disabled, and
P5 independently rejects disallowed sender/attendee domains and booking limits.

**Decision:** retain `prefs.yaml` for calendar preferences and legacy sender restrictions; owner
policy narrows those limits (attendee ceiling uses the stricter value, and booking domains must also
pass the existing allowed/blocked-domain check). VIP senders from `prefs.yaml` remain deferred.

**Verified:** focused policy, deferral, gateway and scheduler tests pass; the full **153-test** suite,
`make lint`, isolated offline demo, and local live-Reader smoke test passed. Demo run chains and index
verified; no external model or provider was contacted.

## 16. Specified Phase 4 update — bounded planner

**Change:** added an optional Anthropic Messages API planner, disabled by default. It receives
candidate times and duration only, must query one exact candidate interval using the registered
`calendar.freebusy` tool through `PolicyGateway`, and can retain or downgrade the deterministic
decision only. Out-of-bounds tools, invalid output, provider errors, missing credentials, and budget
limits fall back to the fixed pipeline. The call is bounded to one tool and two model requests,
128 output tokens per request, a configured timeout (≤20 seconds), and a `$0.01` cost reservation.

**Decision:** keep all existing deterministic stages authoritative. The planner cannot invent slots
or execute side effects; even a `BOOK` decision proceeds through the existing P5 gateway and
two-phase booking checks. Planner inputs exclude raw email, sender addresses, and event titles.

**Verified:** planner protocol/fallback tests use `httpx.MockTransport` only; no Anthropic key or
external service was used. Full **163-test** suite, `make lint`, and isolated offline demo passed;
all seven demo runs and the trace index verified.

**Not verified:** compatibility, latency, pricing, and actual tool-use behavior against Anthropic's
hosted API. The `$0.01` amount is a preflight reservation, not provider-reported billing.

## 17. Specified Phase 5 update — triggers, triage, and digest

**Change:** added persisted triage records and categories (meeting, question, FYI, newsletter,
spam, suspicious), plus SQLite-backed scheduled jobs for a one-time 24-hour sender nudge,
booked-meeting reminder, post-meeting action-item record, and daily owner digest. The mailbox
watcher and dashboard worker run due jobs; new mail cancels a pending sender nudge. The dashboard
now labels its custom-message control **Simulate incoming mail** and exposes triage counts plus
sanitized pending/running/failed job state.

**Decision:** keep scheduled jobs local and deterministic, and route every read/effect through the
same policy gateway. Scheduler-only tools cannot be used by the Reader, planner, or normal Act stage.
The daily digest is addressed only to `prefs.owner_email`; scheduled replies are bound to a claimed
job, original thread, and original sender. Suspicious input is recorded for owner attention without
a provider label/send action, preserving the zero-tool-call quarantine invariant.

**Verified:** focused Phase 5 tests pass; the full **173-test** suite and `make lint` pass. An
isolated `make demo` completed all seven outcomes, verified each run chain and the index, and
confirmed zero tool calls for the quarantined sample. No credentials, real providers, or recipients
were used.

**Not verified:** long-running watcher behavior, dashboard browser interaction, and actual
scheduled-email delivery through external providers.

## 18. Specified Phase 6 update — multi-turn threads

**Change:** persisted thread statuses are now `awaiting_sender`, `confirmed`, `rescheduling`, and
`closed`, with legacy statuses migrated on startup. A sender's affirmative reply to a proposal
books its first pending option. Confirmed MeetingPilot-owned events can be rescheduled in place;
date-only requests preserve the existing local time and duration. The move is rechecked for
ownership and conflicts, read back, and rolled back when verification fails. Sender mismatch,
foreign events, and unverified rollback state fail closed. Pending nudges are cancelled on a
matching sender reply; silence still results in a single nudge and closure.

**Decision:** preserve foreign calendar events, even when they are mentioned in an existing thread.
An event left in `rescheduling` after rollback cannot be changed automatically again and requires
owner review. Existing confirmed bookings remain intact when a reschedule attempt is deferred.

**Near miss:** the first regression run showed that the exact phrase “Yes confirmed” was not
recognized by the affirmative-response matcher, leaving a proposal pending. The matcher was
expanded to accept that phrase and the end-to-end proposal/confirmation test now verifies booking.
Details are recorded in `FAILURES.md`.

**Verified:** seven new lifecycle tests cover affirmative selection, “Next Friday works better,”
reply-failure state retention, foreign-event refusal, sender isolation, unverified rollback handling,
and legacy status migration. The full **180-test** suite and `make lint` pass.
All verification uses local mock mail/calendar providers; no external provider or recipient was
contacted.

**Not verified:** rescheduling against a real CalDAV server, live-provider rollback behavior, or
owner intervention UX for an event whose rollback cannot be verified.

## 19. Specified Phase 7 update — robust kill

**Change:** `.kill` and `KILL` sentinels are monitored independently of the event loop; dashboard,
CLI, and sentinel triggers halt active runs and scheduled jobs. Reader, SMTP, Mailpit, and CalDAV
adapters register active-I/O abort callbacks. The gateway logs started/cancelled calls, refuses
queued calls after halt, and protects irreversible send/confirm dispatch with an event-loop-specific
commit barrier. Killed runs roll back only their tracked tentative holds through the gateway and
discard only tracked drafts inside the configured drafts directory. Scheduled jobs finish with a
cancelled state and a `HALTED` run record. The dashboard exposes the kill report and broadcasts one
`KILLED` event per halt; watcher loops pause until acknowledged resume.

**Decision:** an asynchronous dashboard kill waits only for the irreversible dispatch startup
boundary, then cancels the active operation and closes registered I/O. If a provider has already
committed an effect before a synchronous sentinel/CLI kill, the system reports that completion
instead of claiming it was undone. Cleanup failures are visible in the report and logs; automatic
cleanup cannot extend to foreign events or untracked drafts.

**Near miss:** an initial implementation held the commit lock for the entire provider call, which
prevented a dashboard kill from cancelling an in-flight scheduled send. A slow mock-send regression
exposed the behavior. The barrier now covers dispatch startup only; cancellation can proceed after
the operation begins. The same test also verifies the job is marked cancelled and no mock message
is written. Details are in `FAILURES.md`.

**Verified:** the full **194-test** suite passes, `make lint` passes, and the isolated offline demo
completes all seven scenarios with each run chain and the index chain verified. Focused tests cover
sentinel detection after resume, callback cancellation for Reader streams and SMTP/CalDAV requests,
daily digest and concurrent job cancellation, cross-loop commit locks, interrupted scheduled jobs,
tentative-hold rollback, draft removal, and dashboard/sentinel SSE broadcasts. Verification used
local mock transports and loopback HTTP stubs; no external provider, credential, or recipient was
used.

**Not verified:** cancellation behavior against live provider servers or reversal of an effect
already committed by a remote provider before cancellation.

## 20. Specified Phase 8 update — dashboard overhaul

**Change:** the SSE dashboard now renders expandable policy-decision cards with explanations and
rule IDs, a seven-day calendar with busy/tentative/confirmed states and visible kill-switch
rollback IDs, persisted thread cards with status chips, local persona presets, lifetime autonomy
aggregates, and a rolling ten-second event counter with a halted/quiet-state banner. The API exposes
only allowlisted audit fields and selected thread fields; raw tool arguments are not sent to the UI.
The simulation endpoint and controls are disabled unless mock mail/calendar, cassette/stub Reader,
and no planner are configured.

**Decision:** keep the dashboard as the existing static vanilla-JavaScript page and build its
explanations and metrics from persisted audit/run state. A persona is a local synthetic message, not
a live mailbox participant; server-side gating prevents simulated requests from reaching live
providers.

**Verified:** the full **200-test** suite, `make lint`, and the isolated seven-scenario mock demo pass.
Dashboard API tests cover audit/thread field sanitization, lifetime autonomy aggregates, and denial
of simulation for each non-local provider/model/planner condition. A browser session confirmed the
week calendar, thread list, policy explanation/rules cards, local persona interaction, and mock-only
simulation. The simulated email used only local mock mail/calendar and cassette/stub components.

**Not verified:** accessibility assessment, external-browser layout differences, or any live
provider behavior. Dashboard simulation against live providers is intentionally blocked.

## 21. Specified Phase 9 update — local counterparty simulator

**Change:** `meetingpilot simulate-counterparties` runs the picky-client, serial-rescheduler, and
spam/injection personas. Each exchange is written into a per-invocation local JSON mailbox and
processed through the normal ten-stage orchestrator; replies are written by the mock mail adapter.
The runner supports `--persona` for one scenario or defaults to all three, and reports each run ID,
outcome, tool count, and human-intervention count.

**Decision:** persona dialogue uses deterministic scripted replies, while the MeetingPilot side uses
the configured `cassette` or rule-based `stub` Reader. A separate generative persona model was not
added: the scenario runner stays reproducible and never contacts a model endpoint, while exercising
the actual local negotiation, scheduling, rescheduling, quarantine, and audit paths. The shared
configuration guard refuses non-local model/planner/mail/calendar modes.

**Verified:** the full **202-test** suite, `make lint`, and isolated seven-scenario mock demo pass.
The command was run end-to-end with all three personas: picky client BOOK→RESCHEDULED, serial
rescheduler BOOK→RESCHEDULED→RESCHEDULED, and injector QUARANTINED with zero tool calls. Every
scenario completed with zero human interventions; run and index hash chains verified.

**Not verified:** behavior with generative persona models or any real mail/model/calendar provider;
those paths are intentionally excluded.

**Next:** proceed to specified Phase 10 — polish, evaluation, and Trap Pack expansion — with a
separate tested commit.

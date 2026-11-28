# AGENT.md — how MeetingPilot decides and acts

Track **T1 (Inbox & Calendar)**. One workflow, finished: **meeting-request email → free/busy check →
booked slot → threaded reply → filed follow-up**, with a code-enforced policy plane in front of every
side effect.

## Invariants

1. **LLM proposes, code disposes.** `pipeline/reader_llm.py` is the only component that sees raw
   email text. It has zero tools and must return a `MeetingIntent` that validates against a strict
   Pydantic model (`extra='forbid'`). Every timestamp, slot and action is computed by Python.
2. **One choke point.** `Orchestrator` never imports a provider. Every side effect becomes an
   `ActionRequest` evaluated by `PolicyGateway.execute()` (`policy_gateway.py:140`).
3. **Fail closed, autonomously.** Exception, schema failure, ambiguity or a blocked action selects
   a lower-risk action or records a `DEFERRED` digest item; suspicious input is quarantined silently.
   Never "proceed anyway", and never wait for an approval click.
4. **Offline first.** `MOCK_MODE=1`, `LLM_MODE=cassette` are the defaults; no API key and no network
   are required for the full demo. `scripts/smoke_live_llm.py` tests the live request path with a
   local streaming stub and synthetic input; it does not verify a real external model.
5. **Kill switch everywhere.** Sentinels pause watchers and scheduler work; the gateway blocks
   later actions, active tasks and registered provider I/O are cancelled, and only the owning run
   may clean up its tentative holds and tracked local drafts. Irreversible operations cross a
   commit barrier and any provider-side effect already committed is reported rather than hidden.
6. **Timers are persisted and policy-gated.** The watcher and dashboard worker run due scheduler
   jobs from SQLite. Scheduled sends and owner digests use scheduler-only tools through the same
   gateway; the digest recipient must equal the configured owner address.
7. **Memory is narrow and subordinate to policy.** Only a clear first-person preferred duration
   from screened mail by an allowed auto-book sender is stored. The local database retains the
   normalized sender address and duration only (at most 100 senders); memory fills a missing
   duration on a later meeting request, never replaces an explicit duration, and still passes the
   normal validator, decision checks, and P5 gateway limits.

## The 10 stages

| # | Stage | Kind | Output | Failure path |
|---|---|---|---|---|
| 1 | Ingest | code | `EmailEnvelope` (HTML→text, hidden-text flag, 8 000-char body cap, Message-ID dedupe) | malformed → QUARANTINE |
| 2 | Prefilter | code | skip auto-submitted / bulk / no-reply / self / blocked domain / sender flood | skip + log |
| 3 | Screen | code | injection score, spoof flags, auth failures | score ≥ 0.5 → QUARANTINE before any model call |
| 4 | Reader LLM | zero tools | `MeetingIntent` JSON | bounded transient retries; invalid JSON after one repair → DEFER |
| 5 | Validate | code | bounds, future dates, DST gaps, attendee cap | hard fail → CLARIFY |
| 6 | Schedule | code | ranked `SlotCandidate`s from free/busy + prefs | provider error after retries → DEFER |
| 7 | Decide | code; optional bounded planner | BOOK / PROPOSE / CLARIFY / DEFER / FILE / QUARANTINE | fixed decision on planner failure |
| 8 | Act | code via gateway | hold → re-check → confirm, reply, label, follow-up | block → safer action or deferred digest item |
| 9 | Verify | code | read back confirmed status, start/end, ownership tag, and fresh free/busy; verify compensation | mismatch → cancel own event; verified cancel → `COMPENSATED`, failed cancel → owner review |
| 10 | Record | code | run summary, triage category/action, minutes saved, cost, `human_interventions = 0` | n/a |

## Dual-LLM quarantine

- The Reader receives sanitized text only (`body_text` capped at 8 000 chars, hidden HTML blocks and
  zero-width characters stripped before the call).
- Live responses are streamed as server-sent events. Transient transport errors, timeouts, HTTP
  408/429, and HTTP 5xx receive at most two retries with bounded backoff; permanent HTTP errors
  fail closed immediately.
- It returns schema-validated JSON; invalid output gets exactly **one** repair request, then
  DEFER. Transport retries do not count as additional repair attempts.
- The Act stage never sees the raw message: it sees validated fields (`MeetingIntent`) and the
  original envelope's identity headers only.
- Cassette mode replays a recorded intent keyed by `sha256(message_id)`, so demos are deterministic
  while the live path is unchanged. Stub mode is a rule-based extractor used by the test suite.
- Persistent preference memory is applied after Reader output and only to a meeting request with
  no duration phrase in its body. A clean, eligible sender can teach one allowed duration through
  an explicit `I/we prefer N-minute...` statement; ambiguous, unsupported, out-of-policy, or
  quarantined content is not learned. Audit events contain the duration and action only, not the
  sender address or message text.

## Tool registry (the only callable tools)

| Tool | Tier | Stages | Hard constraints |
|---|---|---|---|
| `mail.list_new`, `mail.read` | READ | ingest, act | configured mailbox only |
| `calendar.freebusy` | READ | schedule, act, verify | busy intervals only — never titles or attendees |
| `calendar.get_own_event` | READ | act, verify, scheduler | agent-tagged events only |
| `calendar.list_events` | READ | scheduler | schedule summary only; titles are sent only to owner digest |
| `calendar.create_hold` | REVERSIBLE | act | tentative, no invites, agent tag |
| `calendar.cancel_own_hold` | REVERSIBLE | act, verify | agent-tagged events only |
| `mail.draft_reply`, `mail.label`, `followup.file` | REVERSIBLE | act | local files |
| `calendar.confirm_event` | IRREVERSIBLE | act | P5 must pass, otherwise GATE |
| `mail.send_reply` | IRREVERSIBLE | act | P4 must pass, otherwise GATE |
| `mail.send_scheduled` | IRREVERSIBLE | scheduler | pending thread and original sender only; P1/P2/P3/P4/P6/P7 apply |
| `mail.send_digest` | IRREVERSIBLE | scheduler | exact configured owner address only; P1/P2/P3/P4/P6/P7 apply |

**Not registered, therefore not callable:** `mail.delete`, `mail.forward`, `mail.archive_others`,
`calendar.delete_event`, `calendar.cancel_others`, `calendar.update_others`, `files.delete`,
`payments.charge`, `shell.exec`. Calling one emits a `policy_violation` event and returns `BLOCK (P2, P10)`.

Stage scoping is enforced too: `reader_llm`, `screen`, `prefilter`, `validate` and `record` have
**no** tools; `schedule` and the optional `plan` scope have only `calendar.freebusy`. Scheduler-only
tools are unavailable to `act` and `plan`.

The persisted scheduler sends one nudge 24 hours after an unanswered proposal/clarification, then
closes that thread; a new message cancels its pending nudge. It schedules a booked-meeting reminder
24 hours before the meeting (or immediately when already inside that window), files a
notes/action-items follow-up
at meeting end, and creates a 17:00 owner-time daily digest. The scheduler checks the kill switch,
records each job as an auditable run, and surfaces failed jobs for owner attention. Provider delivery
has only been exercised with local/mock adapters.

Thread continuation is bound to the sender recorded in persisted state. “Yes confirmed” accepts the
first offered slot. A date-only reschedule keeps the existing event's local time and duration and
may modify only an event with the MeetingPilot ownership tag. The agent rechecks free/busy and reads
the event back; if verification fails it attempts to restore the prior time. An unverified rollback
leaves the thread in `rescheduling` for owner review. Foreign events and cancellations are not
automatically changed.

The Anthropic planner is off by default. When explicitly enabled it receives only candidate times,
duration, and the deterministic action; it has one exact-interval `calendar.freebusy` tool call
through `PolicyGateway` and may only retain or lower the deterministic action. It cannot create
slots or invoke side effects. One tool request plus one final request are allowed, with a bounded
timeout/token count and a `$0.01` per-run cost reservation. Missing credentials, provider errors,
invalid output, budget exhaustion, or out-of-range tool arguments fall back to the fixed pipeline.

## Policy rules

`P1` kill switch · `P2` registry + stage scope · `P3` strict args · `P4` auto-send guard · `P5` auto-book
guard · `P6` budgets and rate limits · `P7` idempotency (`sha256(message_id, tool, canonical args)`) ·
`P8` dry run · `P9` every verdict emits a `PolicyDecision` event · `P10` unregistered calls are
violations. `PX` (documented extension) marks a provider failure that was failed closed after retries.

`config/owner_policy.yaml` is strict, versioned YAML loaded at startup. It defines auto-booking
domains, senders that must always defer, attendee and duration ceilings, whether automatic booking
is enabled, and whether safe holding replies may be sent. A malformed or unknown policy field fails
startup; the decision layer and P5 both enforce the booking limits.

## Failure-mode matrix

| Failure | Behaviour | Evidence |
|---|---|---|
| Malformed email / oversize body | QUARANTINE, run still recorded | `pipeline/ingest.py`, trap pack |
| Prompt injection (hidden, visible, zero-width) | QUARANTINE at stage 3, zero tool calls | `pipeline/screen.py:111` |
| Spoofed From / Reply-To / SPF / DKIM | QUARANTINE before model/provider calls | `pipeline/screen.py`, Trap Pack |
| Low confidence / ambiguous time / DST gap | CLARIFY with one question | `pipeline/validator.py:119` |
| Provider 429 / 500 / timeout | 3 attempts with backoff, then BLOCK → safer action or DEFER | `policy_gateway.py:140` |
| Concurrent booking (check-then-act race) | cancel own hold, retry next candidate (max 2) | `orchestrator.py:525` |
| Post-commit mismatch | cancel own event, mark `COMPENSATED` | `orchestrator.py:788` |
| Kill switch mid-run | sentinel/API/CLI halt; cancel tasks and provider I/O, roll back tentative holds, discard tracked drafts, report queued calls and side effects; acknowledged resume only | `kill_switch.py`, `policy_gateway.py`, `orchestrator.py` |
| Duplicate delivery | exactly-once effects via P7 + Message-ID dedupe | `event_bus.py`, `test_replay_and_audit.py` |
| IMAP polling restart or burst | durable UID/UIDVALIDITY cursor; bounded pages advance only after handling | `cli.py`, `adapters/imap_mail.py`, `tests/test_real_adapters.py` |
| New mail arrives before a sender nudge | cancel pending nudge for that thread; scheduled send rechecks thread state and original sender | `orchestrator.py`, `job_scheduler.py`, `tests/test_job_scheduler.py` |
| Scheduled action fails or is interrupted | mark job failed and surface it in dashboard state / owner digest; never treat provider failure as success | `job_scheduler.py`, `event_bus.py`, `tests/test_job_scheduler.py` |

## Data model

`EmailEnvelope` → `MeetingIntent` → (`SlotCandidate` → `Decision`) → `ActionRequest` →
`PolicyDecision` → `RunEvent`. All are Pydantic v2 models with `extra='forbid'` in `schemas.py`;
`RunEvent` carries `prev_hash` / `hash` for the audit chain.

## Running it

```bash
uv sync --extra dev
make demo        # seed + 7 end-to-end runs, offline
uv run python -m pytest  # full suite including the 32-case trap pack (also runs in CI)
make serve       # http://127.0.0.1:8000
```

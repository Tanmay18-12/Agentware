# MeetingPilot

An unattended agent that turns a meeting-request email into a booked calendar slot, a threaded
reply and a filed follow-up — and refuses to do anything it should not.

Built for **Hackathon Raptors · Agentware 2026 · Track T1 (Inbox & Calendar)**.

```
$ cp .env.example .env
$ uv sync --extra dev
$ make demo          # seed sandbox + full offline end-to-end run
$ uv run meetingpilot simulate-counterparties # multi-turn local mail scenarios
$ uv run python scripts/eval.py              # 21 deterministic local-only evaluations
```

`make demo` needs **no API keys and no network**. `MOCK_MODE=1` and `LLM_MODE=cassette` are the
defaults: the mailbox is `sandbox/inbox/`, the calendar is `sandbox/calendar.db`, and the Reader
LLM replays recorded model output (switch to `LLM_MODE=live` with `OPENAI_API_KEY` for real calls).

Real providers are opt-in and still login-free: `MAIL_PROVIDER=mailpit|imap` and
`CALENDAR_PROVIDER=caldav` (see [below](#running-against-open-source-mail-and-calendar)).

Dashboard: `make serve` → <http://127.0.0.1:8000>. It includes live policy explanations, a
week calendar, tracked conversation threads, autonomy metrics and local-only persona simulations.

`uv run meetingpilot simulate-counterparties` runs the picky-client, serial-rescheduler, and
injection-probe conversations through the normal pipeline and local mock mail. Persona replies are
deterministic scripts; no separate model endpoint, credential, or real recipient is used. The command
refuses to run unless all configured model and provider paths are local.

To exercise the live-LLM request path without an API key or external service, run
`uv run python scripts/smoke_live_llm.py`. It starts a local streaming stub, processes a synthetic
email through the full pipeline, and writes a verified trace under
`sandbox/live_llm_smoke/run_<id>/traces/`. Each invocation gets an isolated runtime directory.
This verifies the live-mode integration against a loopback stub;
it does **not** verify behavior against a real model provider.

## Architecture

```
TRIGGERS                     ORCHESTRATOR (10 stages, deterministic)
mailbox watch ─► 1 Ingest  2 Prefilter  3 Screen  4 Reader LLM (0 tools)
simulate mail ─► 5 Validate  6 Scheduler  7 Decide  8 Act  9 Verify  10 Record
                                     │
                                     ▼
                       POLICY GATEWAY (single choke point, P1–P10)
                          │                    │
                          ▼                    ▼
                 provider adapters      persisted owner digest / follow-up jobs

watch / dashboard worker ──► persisted job scheduler ──► POLICY GATEWAY

every step ──► EVENT BUS ──┬─► hash-chained JSONL audit (traces/)
                           ├─► SQLite state, budgets, idempotency
                           └─► live dashboard over SSE + cost meter
```

Application diagnostics are structured JSON logs with run/step context; audit and replay continue to
use the hash-chained JSONL event traces.

- **LLM proposes, code disposes.** The only model that sees raw email text has zero tools and must
  return schema-valid JSON. Dates, slots and side effects are computed in Python.
- **One choke point.** `Orchestrator` never imports a provider. Every side effect is an
  `ActionRequest` evaluated by `PolicyGateway.execute()`.
- **Fail closed, autonomously.** Uncertain or blocked work uses a lower-risk action or is recorded
  as `DEFERRED`; suspicious messages are quarantined. No approval clicks occur during a run.
- **Owner-controlled autonomy.** `config/owner_policy.yaml` is strictly validated at startup and
  sets booking domains, sender deferrals, attendee/duration limits, and whether a holding reply may
  be sent. Disabling auto-booking still allows safe proposals, but never a calendar confirmation.
  Policy limits are checked both during decisions and at the policy gateway.
- **Optional bounded planner.** `PLANNER_MODE=anthropic` enables a small Anthropic planner that can
  query only the exact candidate interval through the policy gateway and choose only the fixed
  decision or a safer downgrade. It is off by default; failures use the deterministic pipeline.
  Planner requests send candidate times and duration, not raw email text. The provider path is
  tested only with a local mock transport, not a real Anthropic account.
- **Kill switch everywhere.** Dashboard, CLI, `.kill`, and `KILL` sentinel triggers stop active
  jobs, cancel in-flight provider I/O where supported, and block new gateway actions. Tentative
  holds are rolled back, tracked local drafts are discarded, and the dashboard emits `KILLED`.
  Irreversible send/confirm calls use a commit barrier; provider-side effects already committed
  before cancellation cannot be undone and are counted in the kill report.
- **Resumable IMAP polling.** `watch` checkpoints UID and UIDVALIDITY in the local state database,
  processes bounded pages, and advances only after each message has been handled or explicitly
  skipped as duplicate/malformed.
- **Persisted follow-up jobs.** The watcher and dashboard worker process due local jobs: one
  24-hour nudge for an unanswered proposal/clarification, a meeting reminder (scheduled up to
  24 hours before), a post-meeting action-item record, and a daily owner digest at 17:00 in the
  owner's timezone. New thread mail cancels a pending sender nudge. Digest delivery is restricted
  to the configured owner address by the policy gateway.
- **Multi-turn threads.** A sender can confirm a proposed option in the same thread. A confirmed
  MeetingPilot-owned event can be moved by a date-only reply while retaining its time and duration;
  foreign events are never changed. Ownership, conflicts, and the final calendar state are checked
  before the move is accepted.
- **Inbox triage.** Valid incoming mail is categorized for reporting (meeting, question, FYI,
  newsletter, spam, or suspicious); suspicious mail is quarantined without provider actions.
  Dashboard state exposes today's category counts and sanitized scheduled-job status.
- **Live Reader.** Live responses stream as server-sent events, transient HTTP/transport failures
  receive bounded retries, and invalid structured output gets one repair attempt. Cassette remains
  the default for offline judging.
- **Bounded preference memory.** For eligible senders, the app remembers only an explicit
  first-person preferred meeting duration from a screened message. It stores the normalized sender
  address and an allowed duration (not message text), applies it only when a later meeting request
  omits duration, and never overrides explicit request values or owner policy.
- **Offline evaluation.** `uv run python scripts/eval.py` runs 21 synthetic scenarios with mock
  mail/calendar adapters and the stub Reader in isolated temporary state. It reports decision
  correctness, autonomous completion, and audit-chain rates; it makes no provider calls and writes
  no traces into the repository.

See [`AGENT.md`](AGENT.md) for the stage/tool tables and [`SAFETY.md`](SAFETY.md) for the
rule → code → test mapping behind the four safety features.

## CLI cheat sheet

```bash
meetingpilot seed                     # seed sandbox calendar + sample emails + cassettes
meetingpilot demo                     # run the full demonstrate script end-to-end
meetingpilot watch                    # poll sandbox/inbox/ forever
meetingpilot inject FILE|--text "..."  # simulate one incoming email through the pipeline
meetingpilot kill                     # trip the kill switch (also: dashboard button, touch .kill or KILL)
meetingpilot resume --ack             # clear HALTED state, requires explicit acknowledgement
meetingpilot explain RUN_ID           # human-readable timeline
meetingpilot replay RUN_ID            # re-run from recorded inputs, assert identical decisions
meetingpilot verify-chain [RUN_ID]    # detect tampering in the audit trail
uv run python scripts/eval.py         # deterministic local-only evaluation
meetingpilot serve                    # dashboard + SSE
```

## Safety, in one table

| Feature | Mechanism | Where |
|---|---|---|
| Guardrails | tool registry + stage scoping, P1–P10 at one gateway | `src/meetingpilot/policy_gateway.py` |
| Live monitoring | FastAPI + SSE, single-file dashboard, cost meter, queue | `src/meetingpilot/server.py`, `static/index.html` |
| Kill switch | `.kill`/`KILL` sentinels, task and provider-I/O cancellation, hold/draft cleanup, `resume --ack` | `src/meetingpilot/kill_switch.py` |
| Audit trail | append-only JSONL, `prev_hash` chain, `explain`/`replay`/`verify-chain` | `src/meetingpilot/event_bus.py` |

## Tests

```bash
make test     # gateway fuzzing, DST scheduler, kill latency, replay/tamper, trap pack,
              # IMAP/SMTP + Mailpit + CalDAV gateway and fault-injection tests
```

The persisted job scheduler runs while `meetingpilot watch` or the dashboard server is active.
The dashboard's **Simulate incoming mail** control is a local test trigger; live mailbox intake
comes from the configured watcher. Scheduler delivery and real-provider timing have not been
verified against live recipients.

## Running against open-source mail and calendar

Judges can point the same pipeline at real, local, no-account servers. Mock stays the default.

```bash
docker compose up -d          # Mailpit (SMTP 1025, UI/API 8025) + Radicale (CalDAV 5232)

# .env
MAIL_PROVIDER=mailpit         # mock | imap | mailpit
CALENDAR_PROVIDER=caldav      # mock | caldav

uv run meetingpilot watch     # poll the real inbox
uv run python scripts/send_sample_email.py "Can we meet tomorrow at 10:00 IST for 30 min?"
uv run meetingpilot serve     # dashboard (reads the same run state)
```

- **Mailpit** has no IMAP server (only SMTP, POP3 and an HTTP API), so `mail_provider=mailpit`
  reads through `MAILPIT_URL` and replies over SMTP. Replies and receipts appear in
  <http://127.0.0.1:8025>; the dashboard's Outbox keeps a local `.eml` mirror.
- **IMAP** (`MAIL_PROVIDER=imap`) works with Dovecot, GreenMail or any RFC 3501 server; set
  `IMAP_HOST/PORT/USER/PASSWORD`, `IMAP_SSL`, `SMTP_*`.
- **CalDAV** (`CALENDAR_PROVIDER=caldav`) works with Radicale, Baikal or Nextcloud. The adapter
  creates the `meetingpilot` collection on first use; `CALDAV_URL` includes the principal, e.g.
  `http://127.0.0.1:5232/owner/`.
- `seed`/`demo` still build the mock world and refuse to run while a real provider is selected.
- Add `MOCK_MODE=0` with real providers if you want the production domain allowlist enforced;
  mock mode deliberately skips that one P4 check so the sandbox stays frictionless.

To get a conflict in Radicale, add a busy event with any CalDAV client, or:

```bash
curl -u owner:owner -X PUT http://127.0.0.1:5232/owner/meetingpilot/busy.ics \
  -H 'Content-Type: text/calendar' \
  --data-binary $'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:busy-1\r\nDTSTART:20261130T043000Z\r\nDTEND:20261130T053000Z\r\nSUMMARY:Busy\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'
```

## Honest limits

- Mock remains the default. Real adapters are IMAP/SMTP, Mailpit's REST API and CalDAV; Gmail and
  Google Calendar OAuth are not implemented (use an IMAP/CalDAV bridge if you need them).
- The CalDAV reader expands `RRULE`/`EXDATE` for free/busy (DAILY/WEEKLY/MONTHLY/YEARLY, `INTERVAL`,
  `COUNT`, `UNTIL`, `BYDAY`); `BYSETPOS`/`BYMONTHDAY` are not implemented, and the dashboard still
  lists one row per series.
- Follow-ups always go to `sandbox/followups.jsonl`; Mailpit has no folders, so its drafts and
  labels are local files too. IMAP labels are folder **copies**, never moves or deletes.
- Only non-`.ics` attachments are ignored, not parsed.
- One calendar, one owner. No multi-user, no delegation, no shared mailboxes.
- Multi-party external invites are deferred, not auto-confirmed.
- Preference memory is intentionally narrow: explicit eligible-sender duration preferences only.
  It is not a general conversation memory, does not store raw message bodies, and is bounded to the
  latest 100 sender entries in local SQLite.
- `LLM_MODE=live` sends sanitized email text to a third-party model; keep `cassette` for demos.

## License

MIT.

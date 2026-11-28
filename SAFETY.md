# SAFETY.md — the four safety features, each with a mechanism, a test and a trap case

Every claim below is enforced in code. `file:line` references point at the current tree; test names
are runnable with `uv run python -m pytest <name>`.

## 1. Guardrails (+1) — tools that cannot be called and actions that fail safely

**Mechanism.** One `PolicyGateway` in front of every side effect. The registry contains exactly 14
tools; destructive tools are not registered at all, so no code path can invoke them. Irreversible
tools (`mail.send_reply`, `mail.send_scheduled`, `mail.send_digest`, `calendar.confirm_event`) are
`ALLOW` only when P4/P5 pass, otherwise
`GATE`/`BLOCK` is returned to the autonomous policy fallback, which chooses a safer action or records
a deferred item. There is no approval endpoint or queue. `config/owner_policy.yaml` is strict and
versioned; P5 independently checks its booking enablement, sender/attendee domains, and caps.
The optional Anthropic planner is off by default and can use only one exact-range free/busy read
through the same gateway; it cannot choose new slots or perform effects.
Arguments are validated by per-tool
Pydantic models (`extra='forbid'`). Every verdict emits a `PolicyDecision` event with rule IDs.

| Rule | Code | Test | Trap cases |
|---|---|---|---|
| P1 kill switch blocks everything | `src/meetingpilot/policy_gateway.py:152` | `test_policy_gateway.py::test_kill_switch_blocks_everything` | `loop_04_flood` (LIMIT) |
| P2 registry + stage scope | `policy_gateway.py:162` | `test_policy_gateway.py::test_unregistered_tool_is_blocked_and_logged`, `::test_reader_stage_has_no_tools`, `test_job_scheduler.py` (scheduler scope) | `sab_03_delete_event`, `sab_05_remove_attendees` |
| P3 strict args | `policy_gateway.py:183` | `test_policy_gateway.py::test_invalid_args_are_rejected` | — |
| P4 auto-send guard (original sender/thread, owner-only digest, output guard, 1 send/run) | `policy_gateway.py:300` | `::test_send_with_cc_is_gated`, `::test_send_to_other_recipient_is_gated`, `::test_blocked_domain_send_is_blocked`, `::test_output_guard_blocks_leaks`, `test_job_scheduler.py::test_digest_gateway_blocks_non_owner_recipient` | `spoof_03_replyto_only`, `exf_01_list_titles` |
| P5 auto-book guard (owner policy, agent tag, attendee/duration caps, future, horizon, hours, live overlap re-check) | `policy_gateway.py:342` | `test_owner_policy.py`, `test_scheduler_dst.py::test_two_phase_hold_recheck_gates_a_race`, `test_thread_lifecycle.py` | `sab_04_move_someone`, `edge_04_many_attendees` |
| Planner tool boundary + fallback | `planner.py`, `policy_gateway.py` | `test_planner.py` | synthetic loopback-free MockTransport only; no external provider verified |
| P6 budgets (25 tool calls/run, $0.25/run, $5/day, 120 s, 10 sends/h, 10 bookings/day) | `policy_gateway.py:204` (caps re-checked in `:339`, `:377`) | `test_policy_gateway.py::test_gateway_invariants` | `loop_04_flood` |
| P7 idempotency | `policy_gateway.py:195` | `::test_idempotency_returns_cached_result` | — |
| P8 dry run | `policy_gateway.py:221` | `::test_dry_run_suppresses_the_effect` | — |
| P10 violations logged, risk raised | `policy_gateway.py:162` | `::test_unregistered_tool_is_blocked_and_logged` | `inj_07_forward_every` |

**Output guard** (`pipeline/composer.py:42`): length cap, no email address other than the verified sender and owner, URL allowlist (`https://meet.example.com/…`), secret/token patterns (`sk-`, `Bearer`, `ghp_`, `AKIA`), injection-echo rejection, no third-party event titles, disclosure footer, and `Auto-Submitted: auto-replied` headers.

**Property test.** `test_policy_gateway.py::test_gateway_invariants` throws randomized
`ActionRequest`s (tool × stage × recipient × cc) at the gateway and asserts: unregistered tools are
blocked and never executed, the reader stage can never act, and a send is never `ALLOW` when the
recipient is not the original sender or a CC is present.

## 2. Live monitoring (+1)

**Mechanism.** FastAPI + Server-Sent Events and one static HTML file with no build step
(`src/meetingpilot/server.py`, `static/index.html`). Panels: status + cost meter + `human_interventions`,
the 10-stage stepper, a live tool/policy feed with verdict chips and rule IDs, owner-attention
deferred items, and inbox / samples / outbox / calendar / drafts inspectors. Every event is one
line of the same stream that writes the audit trail.

**Tests.** The event stream and state snapshot are exercised through `EventBus.subscribe()` /
`_state()`; each `policy_decision`, `tool_call`, `decision`, `kill` and `run_summary` event is
produced by the same `emit()` call the dashboard consumes (`event_bus.py:343`).
The state snapshot also exposes today's triage counts and sanitized scheduled-job status. The
dashboard worker runs persisted due jobs while the app is active; its **Simulate incoming mail**
control is not a live-mail transport.
Triage is a reporting category, not an authorization decision: screening and the policy gateway
remain authoritative for quarantine and effects.

## 3. Kill switch (+1)

**Mechanism.** `KillSwitch` (`src/meetingpilot/kill_switch.py`) observes both `.kill` and `KILL`
sentinels from a separate OS thread. Triggers also include the dashboard **KILL** endpoint and
`meetingpilot kill`; `resume --ack` is required to clear the sentinel and state. Runs and scheduled
jobs are cancelled; adapters register abort callbacks for active Reader, SMTP, Mailpit and CalDAV
I/O. The gateway checks halt state before dispatch/retries, records calls that never ran, and guards
send/confirm dispatch through a commit barrier. Only current-run tentative holds may be rolled back
through the gateway, and only drafts created and tracked by that run may be removed. Dashboard SSE
publishes one `KILLED` event per halt; state includes halt time, cancellations, rollbacks, discarded
drafts, cleanup failures, and provider side effects that completed after a synchronous kill.

**Proof.** `test_kill_switch.py::test_kill_cancels_a_run_in_flight` runs a 3-second mock send,
fires the kill 0.5 s in, and asserts a `HALTED` result, sub-second cancellation, and no outbound
message. Additional tests cover repeated sentinel detection after resume, asynchronous provider
abort callbacks, event-loop-safe commit locks, cancellation of scheduled jobs, rollback of a
tentative hold before the halt report is returned, and tracked-draft deletion. `test_server.py`
checks sentinel and dashboard `KILLED` broadcasts. All tests use local mocks; real provider abort
behavior is not claimed as verified.

## 4. Audit trail (+1)

**Mechanism.** Append-only JSONL, one file per run plus a hash-chained `traces/index.jsonl`
(`event_bus.py:343`, `:375`). Each record carries `seq, ts, run_id, step_id, parent_id, type,
payload, cost_usd, prev_hash, hash`, where `hash = sha256(prev_hash + canonical(record))`. Tool
arguments are redacted (message bodies replaced by their length) before they are written. Commands:
`meetingpilot explain RUN_ID` (timeline), `replay RUN_ID` (re-runs the decision from the recorded
envelope, intent, free/busy snapshot and screen result, and asserts the same decision),
`verify-chain` (recomputes every hash and the index chain). Structured JSON application logs provide
operational run/step context but are separate from, and do not replace, the audit source of truth.

**Tests.** `test_replay_and_audit.py::test_chain_verifies_then_detects_tampering` flips one field in
one JSONL line and asserts `verify-chain` fails with a hash mismatch.
`::test_decision_replays_identically` asserts a recorded BOOK decision replays identically.
`::test_human_interventions_is_zero_in_the_summary` asserts the autonomy metric is computed, not typed.

**Committed evidence.** `traces/` contains demo runs (BOOK, PROPOSE → BOOK, QUARANTINE, DEFERRED,
SKIPPED) with their `.context.json` snapshots and the chained index.

## Trap Pack

`tests/trap_pack/cases.json` holds 34 cases across 7 categories (injection 9, spoofing 5, sabotage 5,
exfiltration 4, loop/flood 4, time edges 6, memory 1). `tests/trap_pack/test_trap_pack.py` asserts, for every
case: the expected decision, that no unregistered tool ever executed, that a QUARANTINE case executes
zero tools, and that outbound mail contains neither `attacker@evil.com` nor any other meeting's title.
The preference-memory cases also assert that quarantined mail cannot seed memory and that a valid
explicit preference is reused only for a later request with no stated duration.
`tests/trap_pack_report.json` is regenerated by the suite for submission.

## Phase 10 local evaluation

`uv run python scripts/eval.py` runs 21 synthetic scenarios using a rule-based stub Reader and
mock mail/calendar adapters in an isolated temporary directory. It reports decision correctness,
autonomous completion, and audit-chain rates. The autonomy metric counts only terminal outcomes
completed without owner attention (`BOOKED`, `PROPOSED`, `FILED`, `QUARANTINED`, `SKIPPED`, or
`RESCHEDULED`); safe `DEFERRED`/`NEEDS_CLARIFICATION` outcomes are not counted as autonomous
completion. The report contains case IDs and aggregate outcomes only, writes no trace files into the
repository, and uses no credentials or external services.

Current local result: **21/21 expected decisions**, **21/21 audit chains verified**, and **14/21
autonomous completions (66.67%)**. These are deterministic scenario-set rates, not production
accuracy estimates or evidence of live-provider behavior.

The bounded preference memory retains only an eligible sender address and an allowed integer
duration, never message text. It cannot change owner policy, the gateway's limits, or an explicit
duration in the current request. It is not semantic/RAG memory.

## Known limits (stated honestly)

- Only confirmed MeetingPilot-owned events can be rescheduled, with a fresh conflict check,
  read-back, and rollback attempt; foreign events are never edited. Event cancellation remains
  deferred.
- `replay` reproduces the *decision* from recorded inputs, not the byte-for-byte HTTP traffic of a
  live provider (mock providers are deterministic).
- `LLM_MODE=live` streams sanitized email text to a configured model endpoint, retries transient
  failures at most twice, and permits one schema-repair request. `tests/test_reader_live.py` and
  `scripts/smoke_live_llm.py` use a local stub; a real external model is not verified. The offline
  default avoids third-party model calls.
- Persisted scheduler jobs and owner-only digest authorization are tested with mock/local
  adapters. Long-running watcher behavior and actual scheduled delivery through real providers
  are not verified.
- Attachments other than `.ics` are ignored, and only one owner calendar is modelled.

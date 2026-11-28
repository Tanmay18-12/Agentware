# MeetingPilot — Failures and Near Misses

> Living engineering log for bugs, unsafe behavior, and validation/environment failures encountered
> while changing the project. Record observed facts, impact, resolution, and remaining uncertainty;
> do not turn an unverified hypothesis into a root-cause claim.

## 2026-11-28 — Phase 1: live Reader streaming

### Test command could not spawn the pytest console launcher

- **Observed:** `uv run pytest ...` failed with “Failed to spawn: pytest”, while pytest was installed
  and `uv run python -m pytest ...` worked.
- **Investigation:** the checked-in working environment contained a pytest launcher whose shebang
  referenced a previous checkout location.
- **Impact:** command-entry-point/environment issue only; no application test failed.
- **Resolution:** use `uv run python -m pytest` in this relocated checkout. The full suite then
  passed.
- **Follow-up:** the development guide documents the module invocation.

### Demo reset collided with an active dashboard database

- **Observed:** running `make demo` while the dashboard process was active caused SQLite
  `disk I/O error` during state-store initialization. The first run had already reseeded mock
  sandbox data before failing.
- **Impact:** the active local demo database/runtime state was reset; no committed application data
  was lost. Stopping the dashboard and using fresh isolated paths allowed the demo to pass. A
  subsequent run on the default paths also passed with the dashboard stopped.
- **Resolution:** stop the dashboard before `make demo`, or use distinct `SANDBOX_DIR`,
  `DATABASE_PATH`, and `TRACES_DIR` values. The development guide now documents this constraint.
- **Root cause:** not conclusively isolated. SQLite/WAL lifecycle overlap is a plausible explanation,
  but no source-code defect was established in this validation.

### Live-provider verification boundary

- **Observed:** the live Reader and full orchestration path pass against a local SSE HTTP stub using
  synthetic data and mock mail/calendar providers.
- **Safety boundary:** no real model endpoint, account, credential, email, or calendar was used.
- **Remaining uncertainty:** compatibility with a real OpenAI-compatible provider, its streaming
  details, and its accounting for interrupted/failed streams remain unverified. Usage/cost reporting
  can only include usage returned by completed responses.

## Ongoing log

### 2026-11-28 — Unexpected stage error referenced an undefined outcome

- **Observed during review:** the fail-closed handler assigned `summary.outcome` from an undefined
  local variable when a stage raised an unexpected exception. That path would itself raise instead
  of returning a deferred result.
- **Impact:** unexpected internal failures could escape the intended fail-closed outcome and would
  not create an owner-attention item.
- **Root cause:** stale assignment remained in the broad stage-error handler during the decision
  ladder change.
- **Resolution:** the handler now records `DEFERRED` and persists an owner-attention item without
  sending a reply or creating a draft after an unexpected internal failure.
- **Verification:** a regression test injects an unexpected Reader error and confirms the returned
  deferred result and durable item; focused Phase 2 tests pass.
- **Remaining risk:** failure of the local state store itself can still prevent persisting the item.

### 2026-11-28 — Spoofed Reply-To reached free/busy before quarantine

- **Observed:** two Trap Pack cases with a From/Reply-To domain mismatch had a spoof flag but a
  score below the screen threshold. The decision stage later quarantined them, after the pipeline
  had already made a `calendar.freebusy` call.
- **Impact:** no booking or outbound reply occurred, but suspicious mail reached a provider read
  before quarantine, violating the intended pre-tool boundary.
- **Root cause:** orchestration checked `screening.quarantine` before the Reader, but only checked
  `screening.spoof` during the later decision stage.
- **Resolution:** the screen stage now quarantines spoof flags before Reader or provider calls; added
  regression coverage through both affected Trap Pack cases.
- **Verification:** the focused Trap Pack and Phase 2 decision tests pass after the change.
- **Remaining risk:** sender-authentication metadata quality depends on the configured mail provider.

### 2026-11-28 — Quarantine action risked a provider call

- **Observed:** during the Phase 5 quarantine-path implementation, a provider-backed label action
  was briefly included for suspicious messages.
- **Impact:** executing that action would have contradicted the existing Trap Pack invariant that
  quarantined messages make zero provider/tool calls.
- **Root cause:** treating provider labeling as a harmless quarantine annotation overlooked the
  stronger pre-tool boundary already established for suspicious mail.
- **Resolution:** remove provider labeling from quarantine; record the item only in local owner-
  attention state.
- **Verification:** the full test suite passes, and the isolated demo's quarantined sample reports
  zero tool calls. The Trap Pack continues to assert zero tools for quarantine cases.
- **Remaining risk:** owner attention for suspicious messages is local state only; no provider-side
  mailbox label is applied.

### 2026-11-28 — “Yes confirmed” did not accept a proposed slot

- **Observed:** the first Phase 6 end-to-end confirmation test left a proposal in `PROPOSED` after
  the sender replied with the exact phrase “Yes confirmed.”
- **Impact:** a normal affirmative reply could fail to resume a pending proposal and would not book
  the selected option.
- **Root cause:** the affirmative-response expression accepted “yes” and “confirmed” independently,
  but not the common combined phrase.
- **Resolution:** accept “yes confirmed” and “yes, confirmed” variants; keep the match constrained to
  a whole-message affirmative so unrelated text cannot accept a proposal.
- **Verification:** `tests/test_thread_lifecycle.py::test_affirmative_reply_books_first_proposed_slot`
  and the full 180-test suite pass.
- **Remaining risk:** free-form affirmations outside the explicit supported phrases may still need a
  clarification rather than selecting a slot.

### 2026-11-28 — Confirmed booking could be untracked after a reply failure

- **Observed:** code inspection found that the thread's confirmed event identity and reminder jobs
  were persisted only after the confirmation email succeeded.
- **Impact:** if sending the reply failed after the calendar event was confirmed, the thread could
  be closed as deferred without retaining the event reference or reminder schedule.
- **Root cause:** booking state persistence followed the outbound-mail action rather than the
  irreversible calendar confirmation.
- **Resolution:** persist the confirmed thread and meeting follow-ups immediately after calendar
  confirmation and before attempting the reply; a send failure now leaves the event tracked and
  surfaces the mail problem for owner attention.
- **Verification:** `tests/test_thread_lifecycle.py::test_confirmed_event_state_is_persisted_if_reply_send_fails`
  asserts the event and confirmed thread remain linked after a simulated mail transport failure.
- **Remaining risk:** a failed outbound provider may still require an operator to send the local
  draft or otherwise notify the participant.

### 2026-11-28 — Rollback verification needed to recheck event ownership

- **Observed:** review of the reschedule compensation path found that it verified restored times
  and status but did not independently verify the MeetingPilot ownership tag on read-back.
- **Impact:** stale or inconsistent provider read-back could mark a rollback complete without
  confirming the event still belonged to MeetingPilot.
- **Root cause:** rollback verification reused the original event's prior ownership assumption.
- **Resolution:** require the restored event to remain confirmed and carry the MeetingPilot tag
  before returning the thread to `confirmed`; otherwise retain `rescheduling` for owner review.
- **Verification:** `tests/test_thread_lifecycle.py::test_unverified_reschedule_rollback_blocks_future_thread_mutation`
  simulates an unowned rollback read-back and verifies the thread cannot be mutated automatically.
- **Remaining risk:** actual CalDAV race and rollback behavior is not verified against a live server.

### 2026-11-28 — Deferred message could overwrite a different sender's active thread

- **Observed:** review found that a fail-closed deferral could replace persisted thread state even
  when the message sender did not match the recorded participant.
- **Impact:** an unrelated or malformed message in a known thread could discard the original
  participant's confirmed or pending state before the normal decision-layer sender check.
- **Root cause:** thread-state preservation in `_defer` was conditioned on a sender match, despite
  deferral occurring earlier than the decision-layer identity check on some failure paths.
- **Resolution:** preserve confirmed/rescheduling state and preserve pending proposal state when its
  sender differs; defer the new message without replacing the active thread record.
- **Verification:** `tests/test_thread_lifecycle.py::test_deferred_message_from_other_sender_does_not_replace_active_thread`
  asserts the original confirmed state remains intact.
- **Remaining risk:** a mismatched sender may still receive a safe holding response when the
  configured policy permits it; it cannot change the active thread or calendar event.

### 2026-11-28 — Commit barrier initially blocked in-flight scheduled-send cancellation

- **Observed:** the first Phase 7 mock regression held the irreversible-action lock through the
  entire provider await. A kill request waited for a slow scheduled send to finish, after which the
  scheduler incorrectly counted the job as completed.
- **Impact:** dashboard-triggered halt could not cancel an active scheduled send, and the job result
  did not reflect the requested halt.
- **Root cause:** the commit barrier covered the operation's full duration instead of only the
  boundary at which dispatch begins.
- **Resolution:** hold the per-event-loop barrier while the dispatch task gets its first execution
  turn, then release it so a halt can cancel the active operation and invoke provider abort
  callbacks. The scheduler records a cancelled job and a `HALTED` run summary; a synchronous
  provider-side commit that cannot be undone remains explicitly reported.
- **Verification:** `tests/test_kill_switch.py::test_kill_marks_a_scheduled_job_cancelled_and_finishes_its_run`
  uses a slow mock send and asserts no outbox message is written, the job is cancelled, and its run
  is finalized as `HALTED`.
- **Remaining risk:** a remote provider may have committed the send before cancellation closes its
  connection; live-provider behavior remains unverified.

### 2026-11-28 — In-flight abort callbacks could be lost while cancelling tasks

- **Observed:** kill handling cancelled tracked tasks and awaited their completion before invoking
  registered provider-I/O abort callbacks. A task's cleanup could unregister its callback before
  the kill handler took the callback snapshot.
- **Impact:** task cancellation still propagated, but the explicit transport-close callback and its
  cancellation report could be skipped for active Reader, SMTP, or CalDAV operations.
- **Root cause:** callback cancellation was sequenced after awaiting cancelled tasks.
- **Resolution:** request cancellation for all tracked tasks, invoke and record registered abort
  callbacks while their registrations are still available, then await task completion.
- **Verification:** regression tests kill a live Reader stream, blocking local SMTP and CalDAV
  requests, a daily digest, and five concurrent jobs. The full 194-test suite and `make lint` pass;
  the isolated seven-scenario mock demo verifies every run and index chain.
- **Remaining risk:** these transport tests use local stubs only. Behavior against external provider
  servers and effects already committed remotely remains unverified.

### 2026-11-28 — Dashboard simulations were not restricted to mock providers

- **Observed:** `/api/inject` invoked the regular orchestrator without checking the active model,
  planner, mail, or calendar configuration.
- **Impact:** using the dashboard's synthetic persona form with live adapters could have sent
  messages or called an external model/provider. No live request or recipient was used during this
  work.
- **Root cause:** simulation intent was only communicated in UI copy; the server route had no mode
  boundary.
- **Resolution:** the API now refuses simulations unless `MOCK_MODE=1`, Reader mode is `cassette` or
  `stub`, `PLANNER_MODE=off`, and both mail and calendar providers are `mock`. The UI disables the
  simulation controls when this condition is false.
- **Verification:** five API regressions independently disable each non-local configuration; local
  mock API and browser simulation continue to work. Full 200-test suite and mock demo pass.
- **Remaining risk:** the gate trusts provider mode settings; custom adapters mislabeled as `mock`
  are outside this configuration-level check.

### 2026-11-28 — Post-book verification mismatch raised instead of reporting compensation

- **Observed:** `_verify_booking` passed an `outcome` keyword to `_defer`, which did not accept it.
  A calendar read-back mismatch would therefore raise after trying to cancel the booking instead of
  recording whether compensation succeeded. The existing reschedule rollback coverage did not
  exercise this new-booking path.
- **Impact:** a mismatched confirmed event could be cancelled but leave the run without a reliable
  `COMPENSATED` result; the thread could also remain marked confirmed for the now-cancelled event.
- **Root cause:** the post-book compensation path and the shared defer helper had drifted apart, and
  the path lacked a direct regression test.
- **Resolution:** verify confirmed status, start/end, ownership tag, fresh free/busy availability,
  and the cancellation result. A verified cancellation closes the thread as `COMPENSATED`; a failed
  cancellation is surfaced as `DEFERRED` and leaves the thread in owner-review `rescheduling` state.
- **Verification:** `tests/test_action_verification.py` exercises both successful and failed
  compensation with the mock calendar. No live provider or real recipient was used.
- **Remaining risk:** real provider read-back/cancellation semantics and reversal after a remotely
  committed effect remain unverified.

Add later issues using this template:

```text
### YYYY-MM-DD — short description
- Observed:
- Impact:
- Root cause (confirmed or unknown):
- Resolution:
- Verification:
- Remaining risk:
```

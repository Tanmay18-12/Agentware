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

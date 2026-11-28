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

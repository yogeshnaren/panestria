# Stopped native-worker diagnostics

Two-worker CI runs40012690070 attempts1/2 stopped before final review. The original
truncated assertions did not preserve enough detail to identify a cause. Those
failures remain failures; a subsequent local pass does not explain them.

The controller now returns a closed, redacted cause when native execution,
monitoring, scoped gateway authority or a worker future fails. Database lock,
statement, deadlock, serialization and availability failures are distinct.
Other authority denials and unconfirmed execution remain conservative categories.
SQL text, exception messages, paths, account data and native output are omitted.
The existing CI journeys retain complete synthetic worker results in JUnit so
future failures can be investigated without guessing from truncated assertions.

The change does not alter status, claim/launch/publication checks, read-only
monitor semantics, timeouts, retries, capacity release or merge authority. A
category is diagnostic metadata, never evidence of physical return or safe retry.
UNKNOWN invocations and held claims remain held; inspect their canonical state
using the existing Build progress/reconciliation commands. Never clear or repeat
work just because its diagnostic suggests a transient error.

If a database category appears, inspect the actual service/resource observation
before choosing a repair. It does not establish Docker/backup ownership or grant
storage deletion, service reset or backup changes. Missing details remain unknown.

[Component evidence](../../evidence/native-worker-diagnostics-2026-10-23/report.json)
records42 affected real disposable PG/Git/MCP/Docker checks, with3 live cases
excluded. Native/account/capacity/certificates and injected faults are explicit
fixtures. New checks verify private exception text is omitted and uncertain
claims cannot create handoff/approval or release capacity. Existing success,
revocation, cancellation, quota, read-only observation and grant limits remain.
This improves diagnostics; the original intermittent cause remains unresolved
until actual failure evidence identifies it. No live/provider/release pass.

A [later four-case closed-cause check](../../evidence/native-worker-diagnostics-2026-10-23/closed-causes-report.json)
adds known authority-code detail while redacting unknown authority text. It
overlaps two earlier cases and remains separately source-bound; the counts are
not pooled. Other malformed/unrecognized errors stay conservatively generic.

The original diagnostic CI40040656545 retained both workers returning
`scoped_gateway_unknown` before final verification; it does not prove a database
error. A [separate gateway-phase observation](../../evidence/native-worker-diagnostics-2026-10-23/gateway-phases-report.json)
now distinguishes observation deadline, watchdog shutdown and sandbox-return
uncertainty using existing state flags. The same bounds/outcomes remain. The
shared fixture records complete results across native-plan journeys. Its57
focused checks and10 excluded live cases remain a separate source cohort.
Root-cause investigation is still open; no changed timeout or retry is introduced.

## Gateway stop causes (November 2026)

Three later CI Build runs ended `STOPPED`: two in `hermeticity (kernel)` and one
in `behavioral (platform)`. Each failing test took 30–32 s, against 2–5 s when
it passed. That matches one scoped Bash call using its whole 30 s script
budget. The exact phase stays unknown. It was in each run's JUnit
`native_plan_result` property, but those artifacts were kept for seven days and
expired unread. The job logs show only `STOPPED`. On a heavily loaded local
host, the Docker part of one scoped Bash call grew from about 1.2 s to 14–45 s.
Calls then overran the 30 s script budget and the 35 s invocation TTL, and
final checks overran the fixture's 10 s check budget, so final nodes ended
`FAILED`. Stopping is the intended fail-closed result in each case.

Most of those overruns were reported as revocations. After stopping a worker,
the gateway kept probing authority while the worker was reaped. The
invocation's TTL then lapsed, and `invocation_inactive` outranked the
deadline. Now the first stop names the outcome, and no authority probe starts
after a stop. A worker's reason names the gateway outcome:
`scoped_gateway_deadline_exceeded`, `scoped_gateway_authority_revoked` or
`scoped_gateway_cancelled`. Budgets, retries, claims and acceptance are
unchanged.

Since December 2026 a stop by the sandbox for lack of space has a name too:
`scoped_gateway_disk_space_low` or `scoped_gateway_workspace_quota_exceeded`.
[The size limit of a worker's folder](../design/126-WORKSPACE-LIMIT.md) explains
both.

A separate cause also showed up at low host load. A worker's locked claim and
launch transactions had a 300 ms limit. Each task event takes one
database-wide sequence lock until its transaction commits, and a worker
waiting behind another commit hit that limit. The worker stopped with
`database_statement_timeout`. Its partner then broke the fixture barrier 10 s
later. That was 1 STOPPED run in 59. Those gate transactions now use the owner
Build bounds: a 2 s statement timeout and a 1 s lock timeout. Read-only monitor
snapshots keep 300 ms. Registered checks have the same bounds since #378. That
cause produces an 11 s failure, not the 30 s seen in CI.

The longer limits exposed a deadlock with the owner's plan cancel. The cancel
locked the goal row `FOR UPDATE`, then waited for the goal's task rows. A
stopping worker held its task row, and the foreign key of its last event waited
for the goal row. With 300 ms the worker gave up first and lost its record. With
1 s PostgreSQL could end the cancel instead. The plan cancel now locks the goal
`FOR NO KEY UPDATE`, as `CancellationService` already did. Foreign-key checks no
longer wait for that lock, so the worker's record and the cancel both commit.

A worker's handoff had the same deadlock. `PlanStore._goal` locked the goal
`FOR UPDATE`, and the handoff then waited for the event sequence lock. Another
worker's stop record could hold that lock while it waited for the goal. With
300 ms the stop record gave up and was lost. With 1 s, whichever waited first was
lost. If that was the handoff, a verified worker ended `UNCONFIRMED` with
`database_lock_timeout` and stored no handoff. `_goal` now locks the goal
`FOR NO KEY UPDATE` too, so both records are stored. Plan proposals, acceptances,
revisions and locked merge reviews use the same function.

`tests/integration/test_native_plan_execution.py` forces these conflicts: the
plan cancel against a stopping worker, and the handoff against a stop record with
each of the two waiting first. With the old locks those tests fail. The handoff
tests check that both records are stored. How often the deadlocks happened in
real runs is unknown. They don't explain the three CI failures above, whose cause
is still not proven.

Runtime versions include a digest of every `src/panestria/**/*.py`. Editing
those files in a checkout while its tests run is a runtime change. Preflight
then refuses with `public_native_plan_not_eligible`, running workers stop with
`native_build_runtime_changed`, and certificate checks report
`certificate_mismatch`. That is the intended refusal, not a load symptom.

# ADR 0002: Global event sequence and effect digest

Status: recorded for the current R0 implementation. This record does not accept R0.

## Context

Design documents require one global event cursor and one approval fingerprint. Bare PostgreSQL identity allocation does not order commits. An approval must name the owner, project, and exact action that may run.

## Decision

- `panestria.task_event.seq` is `bigint GENERATED ALWAYS AS IDENTITY (CACHE 1)` and `UNIQUE`. Application code does not reset or override it. A rolled-back transaction may leave a gap.
- Both append functions take `pg_advisory_xact_lock(106971, 1)` before the insert and hold that lock until the transaction ends. The functions are `append_event` and `append_domain_event`. Callers do not write another domain row after the append in the same transaction.
- Event replay reads that sequence. JSON carries `seq` as a decimal string.
- The only approval fingerprint is `effect_digest`. It is the SHA-256 of the canonical JSON for `ActionPreview`, including `owner_id`, `project_id`, `task_id`, `action_kind`, contract hash and version, policy version, destination, expected base, candidate hash, required checks, minimum actor, and expiry.
- `approval_request` stores that digest and references the goal together with its owner and project. A stored preview whose recomputed digest differs is `digest_mismatch`. Consumption does not replace the dispatch-time checks.

## Consequences

Two transactions cannot commit events in an order that disagrees with `seq` while both hold this lock. A different owner, project, candidate, or check set is a different digest. This ADR does not add a migration diagram, and it does not record a fresh-host result.

## Note, 2026-12-14: side rows store their event's seq

Remediation item RP 1.7 (review finding ARCH-P2-5) narrows the rule that callers write nothing after the append. Seven side tables have a `seq` column for the event recorded with the same change: `research_request`, `research_source_snapshot`, `research_source_capture`, `research_claim`, `connection_grant_review`, `connection_grant_decision` and `connection_grant_revision`. Before migration 0043 a column default drew those values from `task_event`'s sequence outside this lock, so a side row's `seq` was not its event's `seq` and was not in commit order.

From 0043 each of these commands appends its event first and then inserts the side row with the returned `seq`, under this lock. After its own append it writes only side rows and their child rows, such as claim passages and snapshot artifact links. `commit_fetch` does this twice in one transaction: after the snapshot's event and rows, it appends the capture's event and then inserts the capture. Other commands still write after an append: research submission inserts the task, the question artifact and the acceptance checks after `goal.submitted`. Before it takes the lock, each of these commands locks `FOR KEY SHARE` or stronger every row that its side-row inserts reference and that another command can lock `FOR UPDATE` before its own append. `prepare` and the source-record service take the lock first with `lock_event_sequence` and check for a replay under it. `propose` and `decide` check under the project row lock, and `propose` also inserts with `ON CONFLICT`.

`profile_event`, `local_project_setup`, `curated_example_review` and `curated_example_withdrawal` still take a default from the same sequence. No event accompanies those rows. Their `seq` is unique, but it is not commit-ordered and is not a replay cursor.

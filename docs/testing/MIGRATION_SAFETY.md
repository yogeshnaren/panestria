# Migration safety and the N-1 upgrade harness

Production-readiness plan item 1.19. Release 1 migrations are forward-only
([ADR 0016](../../adr/0016-self-hosted-release-1-scope.md), decision 5): to roll
back, [restore a backup](../user/BACKUP-AND-RESTORE.md) taken before the upgrade. This page covers what protects
a migration run and what every later migration PR must prove.

## What protects a migration run

- **Timeouts.** `migrations/env.py` sets `lock_timeout = 5s` and
  `statement_timeout = 5min` on the migration session. A migration blocked by
  live traffic fails within seconds and rolls back, instead of queueing every
  later query on the table behind its lock. To retry, stop the server or wait
  until it is idle. One run can raise either value:
  `alembic -c migrations/alembic.ini -x lock_timeout=30s -x statement_timeout=30min upgrade head`.
  Unknown `-x` arguments and values that are not PostgreSQL durations are refused.
- **Populated downgrades refuse.** Each downgrade calls
  `refuse_populated_drop` from `migrations/downgrade_guard.py` before its first
  statement. The guard locks every table it names. It refuses when a dropped
  table has rows, or a dropped column holds a value other than its default.
  The whole alembic run is one transaction, so a refusal also undoes the
  downgrades that ran before it. Offline `--sql` downgrades refuse because they
  cannot check data. No override exists. A test that must downgrade a populated
  disposable copy empties it first, as `test_aos_002_migration.py` does.
  Migrations 0018–0041 predate the shared guard and carry equivalent inline
  guards: each checks a root table, and every child table it drops has a
  NOT NULL foreign key chain to that root. 0042, 0043 and 0044 drop no
  table or column, so they have no guard. 0045 uses the shared one: it refuses
  once a memory is purged. 0046 uses it too: it refuses once an agent thread exists,
  and 0047 once a thread has a project folder. 0048 drops nothing. It checks by itself that no phone
  has the role that the older schema does not allow. 0049 uses the shared one: it refuses once the Claude app has
  handed over work.
- **No product downgrade.** The `panestria` CLI has no downgrade or rollback
  command or option. No product module calls an alembic downgrade.
  `tests/contract/test_forward_only_migrations.py` enforces both.

## Installed package: `panestria db`

An installed wheel carries the migrations under `panestria/_migrations` and
runs them with `panestria db`. It uses `PANESTRIA_DATABASE_URL`, or the stored
address of [the installation](OWNER_APP.md), as the other commands do, and prints
JSON. Before `upgrade` changes a stored database, it prints a notice with the folder. A source checkout uses the `migrations/`
directory it already has.

- `panestria db status` prints `current` (null for an empty database), the
  `head` this package ships and `current_is_head`. If an upgrade is pending and the
  database holds data, it also prints the notice `make_a_backup_first` on stderr.
  `upgrade` prints the same notice and goes on, because scripts use it.
- `panestria db upgrade` applies every packaged migration through head and
  prints `UPGRADED` with `from` and `to`, or `CURRENT` when nothing was needed.
  `--lock-timeout` and `--statement-timeout` raise the defaults for one run.
- Refusals print `{"code": …}` on stderr and exit 2:

| Code | Meaning |
|---|---|
| `invalid_database_url` | There is no `PANESTRIA_DATABASE_URL` and no stored address, or it is not a PostgreSQL URL. |
| `invalid_migration_timeout` | A timeout is not a PostgreSQL duration such as `5s` or `10min`. Nothing connected. |
| `database_unavailable` | The database could not be reached. |
| `database_schema_newer_than_package` | A newer release migrated this database. Install that release, or restore the backup taken before it. |
| `migration_lock_timeout` | Live traffic held a lock past the lock timeout. Nothing changed; retry while the server is idle. |
| `migration_statement_timeout` | One statement ran past the statement timeout. Nothing changed. |
| `migration_failed`, `migration_incomplete` | The run failed or stopped short of head. The run is one transaction, so nothing changed. |
| `packaged_asset_missing` | The installed package has no migrations. Reinstall it. |

## What a migration PR adds

1. **A guarded downgrade.** Call
   `refuse_populated_drop(revision, tables=(...), columns={table: (...)})` first,
   naming every table and every non-generated column the downgrade drops.
   A downgrade that drops no table or column has nothing to guard and calls
   no guard: 0042 and 0044 drop two indexes each, and 0043 restores the
   `seq` column defaults it removed, changing no row.
2. **An N-1 upgrade test** with `upgrade_from_previous_head` from
   `tests/migration_harness.py`:

   ```python
   from migration_harness import MigrationDatabase, upgrade_from_previous_head

   BEFORE = "<the revision your migration's down_revision names>"


   def test_upgrade_keeps_data(r1_database: str) -> None:
       def seed(db: MigrationDatabase) -> None:
           with db.connect() as c:  # at BEFORE, just before this PR's migration
               c.execute("INSERT INTO panestria.<table this migration changes> ...")

       def check(db: MigrationDatabase) -> None:
           with db.connect() as c:  # at head
               assert c.execute("SELECT <new column> FROM panestria.<table>").fetchall() == [...]

       upgrade_from_previous_head(r1_database, seed=seed, check=check, start=BEFORE)
   ```

   Name `start`. Without it the harness starts from head-1, which is your
   migration's parent only until the next migration lands. After that the
   test seeds a later revision, so it can fail on a shape your migration
   changed and no longer runs your migration. A downgrade test names both
   revisions for the same reason, as `test_side_table_seq_migration.py` does.

   The harness:
   - migrates a disposable database to `start` (head-1 when omitted) and
     creates the DBOS system schema, as the runtime does;
   - inserts representative rows: goal chains, events, an approval and an
     enqueued DBOS workflow. Then it runs your `seed`;
   - upgrades to head under the production timeouts;
   - asserts that every earlier row in `panestria` and `dbos` is unchanged in
     its original columns;
   - asserts that the full schema of both schemas equals a fresh head install
     with DBOS;
   - runs your `check`.

   A migration that rewrites data lists the affected `"schema.table"` or
   `"schema.table.column"` entries in `changes=`, and its `check` asserts the
   new values. Older upgrade tests go to head as well, so they run your
   migration too: if it rewrites rows that they seed, add the same `changes=`
   there. Lower-level helpers (`disposable_database`, `seed_representative_rows`,
   `assert_rows_preserved`, `MigrationDatabase.schema_fingerprint` and
   `data_snapshot`) are available for targeted tests.
3. **Representative rows that still insert.** If the migration changes a shape
   that `seed_representative_rows` uses, update it in the same PR so it
   describes a real database at head-1. Older tests that name an earlier
   `start` seed it at their revision too, so keep it valid there.

## Tests that only need a migrated database

Use `r1_migration_task`, or `migrated_copy` from the harness. The session
migrates one database and keeps a copy of it as a template. Each test then gets
its own copy in less than 0.1 s instead of running every migration. A test
compares such a copy with a migrated database: schema, rows, sequences and what
PostgreSQL does not copy, such as database settings.

A copy proves nothing about how a migration treats data. Tests of that use
`disposable_database` or `upgrade_from_previous_head`, or start from a copy and
run the migrations down and up again themselves.

Most R0 tests, and those in `tests/e2e`, do the same through `fresh_database` in
`tests/stack_support.py`. They share one server for the whole run. Each test, or
each file with a module fixture, gets a new copy at the same address. A test that
must stop or remove the server may do so: the next call starts a new one. So may a
file that needs a server of its own.

## Running

The tests need Docker and the pinned PostgreSQL image. Each test creates and
drops its own database on the session container started by `r1_database`. They
never touch the owner's review database.

```sh
uv run --frozen pytest tests/integration/test_migration_safety.py tests/contract/test_forward_only_migrations.py -q
```

`test_migration_safety.py` runs in the platform CI lane, and the contract test
runs in the fast lane.

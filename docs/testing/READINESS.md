# Readiness: `/readyz` and `panestria health`

Production-readiness plan item 1.14. `/healthz` says only that the process is
alive. `/readyz` says whether the server can do its work now: it is HTTP 200
when ready and 503 otherwise. `panestria health` runs the same checks from the
terminal, prints the same JSON and exits 0 only when ready.

## What is checked

Every response lists the same five checks, in this order:

| Check | Ready when | Not ready reasons |
|---|---|---|
| `database` | PostgreSQL at `PANESTRIA_DATABASE_URL` answers. | `database_unavailable`, `not_probed` (no URL), `deadline_exceeded` |
| `schema` | Its revision is the head this package ships, the comparison `panestria db status` makes. | `database_schema_behind_package` (behind, or never migrated): run `panestria db upgrade`. `database_schema_newer_than_package`: a newer release migrated it; install that release or restore the backup taken before it. `not_probed` when the database could not be reached. `deadline_exceeded` when the query waited too long, for example for a lock. `probe_failed` when the database refused the query. |
| `model` | Ask's owned model socket accepts a connection. Its bridge creates the socket only once the model answers. | `model_unavailable`, `deadline_exceeded` |
| `docker` | The Docker daemon answers `docker version`, which Build runs need. | `docker_unavailable`, `deadline_exceeded` |
| `executor` | Never. The worker heartbeat arrives with the worker (plan 2.3). | Always `not_configured` / `not_implemented`, and it never blocks readiness. |

The database and its schema are always required. `model` and `docker` are
required only by a server that uses them:

| Server | Requires |
|---|---|
| `panestria serve` with `--build-config` | database, schema, model, docker |
| `panestria serve`, `local serve` (Ask page or Mission Control) | database, schema, model |
| `mission-control serve --build-run` | database, schema, docker |
| Every other mode, and `panestria health` | database, schema |

A dependency the server does not use is reported as `not_configured` with
reason `not_enabled` and never blocks readiness. `panestria health` runs outside
any server, so it checks the database and schema only. The golden surface in
`tests/unit/test_app_profiles.py` pins each mode's list.

## Overall status

- `ready` (HTTP 200, exit 0): every required check is `ready`.
- `not_ready` (HTTP 503, exit 1): a required check is `unavailable`.
- `degraded` (HTTP 503, exit 1): none is unavailable, but one is `degraded`.

When no observation arrives in time, every required check reports the same
bound: `deadline_exceeded` after `PANESTRIA_READINESS_BUDGET_MS` (default 500,
50-2000), `probe_busy` when another poll is still running, or `probe_failed`.
The probe runs in one killable child process; a stuck probe is killed, never
queued. The kill takes the child's whole process group, so a `docker` command
that hangs is stopped with it and does not pile up across polls. PostgreSQL
gets the same limit, so a query that waits for a lock ends there too and does
not keep its connection.

A dependency that hangs therefore makes every required check report
`deadline_exceeded`, not only its own.

The response holds only these names and reason codes. It never contains the
database URL, the model socket path or Docker's output; a response that would
contain configured secret material is refused with HTTP 500
`secret_bearing_output_rejected`.

## Running the tests

```sh
uv run --frozen pytest tests/integration/test_aos_001.py -m "not live" -q
uv run --frozen pytest tests/integration/test_readiness_postgres.py -q
uv run --frozen pytest tests/unit/test_app_profiles.py -q
```

`test_aos_001.py` uses fake probes, a local socket and a fake `docker` binary.
`test_readiness_postgres.py` needs Docker: it starts its own disposable
PostgreSQL, checks a database at the packaged head (HTTP 200, exit 0) and ones
at head-1, empty and from a newer release (HTTP 503, exit 1, with the schema
reason). Neither starts a model or a Docker container of its own.

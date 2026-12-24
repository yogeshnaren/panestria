# Limits on counted work

CI compares counts, not times, with the limits in
[`tests/fixtures/perf_budgets.json`](../../tests/fixtures/perf_budgets.json).
Times vary too much on shared CI machines. These counts do not depend on how fast the machine is.

| Count | Test | CI lane |
| --- | --- | --- |
| New database connections, connections used and SQL statements per request | `tests/integration/test_perf_request_budgets.py` | platform |
| Size of the built dashboard | the same file | platform |
| `docker` processes per sandbox command | the same file | boundary |
| `git` processes per snapshot and per capture | `tests/contract/test_perf_budgets.py` | fast |
| Third-party packages that a command loads | the same file | fast |
| A raised limit has a reason | the same file | fast |

## Run it

```bash
uv run --frozen pytest tests/contract/test_perf_budgets.py tests/integration/test_perf_request_budgets.py
```

This needs Docker with the two pinned test images. The dashboard test is skipped until you run
`npm ci && npm run build` in `apps/mission-control`. In CI it fails if the dashboard is missing.

## Change a limit

A count has to be exactly its limit. The message of a failed test gives the new number.

- **The count went down:** set the limit to the new number in the same pull request, and delete its
  `reason` if it has one. This fails instead of only telling you, because messages in a green run are
  easily missed. A limit that is one too high would also let the next extra connection pass.
- **The count went up:** remove the extra work first. If it is really needed, raise the limit and say why
  in `reason`. The `reason` must be new: the one from an earlier raise does not count.

```json
"GET /v1/activity with the token: connections used": {"limit": 2, "counts": "...", "reason": "Why one more is needed."}
```

The check for the reason compares the file with the commit in `CI_BASE`, or with the point where your branch
left `origin/main`. It cannot see a limit that was renamed or removed, or judge whether a reason is good.
The reviewer has to do that.

## How it is counted

- **Requests** go to the owner app with the instant fake model, on a real PostgreSQL. The project holds two
  goals, two pending approvals and two memories, so a query for each row shows up. The first request is not
  counted, because only it may open connections that later ones reuse. Each test has its own database, and only
  connections to that database count, so nothing from another test is included.
- **Connections:** a running server reuses them, so a request opens no new one after the first. "Connections used"
  also counts the reused ones: each costs about half a millisecond, and a request rarely needs more than one.
- **Queries** are the SQL statements that the code sends, without the BEGIN, COMMIT and ROLLBACK that psycopg adds.
- **Readiness** is counted by calling the check directly. The server runs it in a helper process.
- **Sandbox command:** the test uses a real container. The runner asks again whether the container still runs
  when Docker reports the exit late. How often depends on the machine, so the test waits until Docker has
  recorded the exit, and counts the shortest way.
- **Packages:** a new process with an almost empty environment runs the command. What the machine's own Python
  loads at its start does not count. Modules of Python itself do not count either, because they differ between
  versions, and nor do Panestria's own, because every new source file would need a reason. "Server start" loads
  the server's code and prepares the readiness check, as every server does. The numbers belong to the packages
  in `uv.lock` on Linux.
- **Dashboard:** all files in `dist`, not compressed, rounded up to the next 10 kB so that most small changes
  pass. Two pull requests that each stay below the limit can exceed it together. CI then fails on the second
  one, or on `main`.

## Not counted

- Times, memory and CPU: they vary.
- Event streams: they ask the database again every 0.1 seconds, so their number depends on time. Each round uses
  the same code as the page of events, which has a limit.
- What only the first request does, the database work of a server start, pairing, and the hardware check before
  each Ask.
- Watchdogs during a tool run, and everything else that a Build repeats on a timer.
- Part of the database work: `executemany`, and several statements in one string, count as one query. Savepoints
  and the later reads of a server-side cursor do not count, and neither does a process that connects by itself.
- Programs started with `os.posix_spawn` or `os.system`, or inside `sh -c`. Only `subprocess` is watched.
- Work after the reply, and SQL that is sent directly through `pgconn`.

If a sandbox command uses Docker's engine API instead of the `docker` program (E13 in the efficiency plan), the
limit on `docker` processes falls without less work being done. That change has to replace it with a limit on
requests to the engine.

A connection pool (E18) hides extra work in the same way: a warm pool opens no connection, however many a request
takes from it. That change has to add a limit on connections taken from the pool.

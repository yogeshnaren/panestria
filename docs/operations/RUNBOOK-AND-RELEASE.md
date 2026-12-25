# Operational implementation and release runbook

Implement diagnostics/recovery with their owning slices. The table below states the required behavior; it is not a list of available commands. Recovery today is through the per-feature CLI commands in the [testing runbooks](../testing/) (for example `build`, `plan`, `background reconcile-run`). Operator `backup`, `restore`, `upgrade`, `rollback` and service commands are planned in the [remediation plan](../project/R3-REMEDIATION-PLAN.md) and are not available yet.

| Situation | Observe | Safe action | Prohibited shortcut |
|---|---|---|---|
| Restart | workflow/task/attempt/boot receipts | Create datasource before launch, recover, inspect unfinished effects | Phantom completion or duplicate paid spawn |
| DB unavailable | bounded readiness and correlation | Refuse new writes/admission; reconnect without losing truth | Memory-only authoritative status |
| Stale worker | epoch/heartbeat/process identity | Fence publishes and observe/reconcile old effect | Old callback overwriting new attempt |
| Approval waiting | exact digest/continuation/expiry/policy | Re-preview and resume dispatch vs finalize correctly | Reuse for changed action/base/candidate |
| CAS response lost | effect/base/candidate/destination receipt | Stable protected-ref query or RECONCILING | Blind repeated/forced merge |
| Corrupt/orphan artifact | SHA and live DB refs | Refuse bad evidence, cleanup proven orphan after TTL | Path existence as success or arbitrary root traversal |
| Model OOM/pressure | actual model/resource snapshot | Stop admissions, unload/degrade, preserve state | Restricted cloud fallback |
| Auth/quota/version | safe mode/manifest/error | Disable affected capability/cooldown; owner official repair | Credential extraction/account pooling/hot-loop |
| Search/reader failure | query/redirect/source status | Incomplete/setup-required; retained denial | Guess missing evidence/silent provider switch |
| Trace export down (local OTel; Phoenix is not used, see ADR 0012 proposal) | bounded export status | Turn off export, keep DB truth intact | Trace system deciding task state |
| Cancel | task/attempt/in-flight effect | Stop new actions now, terminate boundedly, reconcile | CANCELLED from signal request alone |
| Upgrade/restore | consistent app+DBOS backup/manifests | Isolated restore; effects reviewed before launch | Blind remote replay or destructive downgrade |

Record commands/exit/reports/hashes/candidate/environment and mock-vs-live modes. Known non-blockers have owner/priority/follow-up; required safety/integrity/functionality failures cannot be waived into PASS.

## S3 local PostgreSQL scaffold

This section starts the local PostgreSQL service and applies all migrations. It is not a backup drill. AOS-001-TC04 (fresh host) passed in a fresh Ubuntu 22.04 VM; see [R0 technical completion](../reviews/R0-TECHNICAL-COMPLETION.md).

Requires Docker Engine 25 or newer and the Compose v2 plugin (2.20.2 or newer), because the database's health check uses `start_interval`. This machine used Docker 29.1.3 and Compose v5.6.0. The image digest is pinned in `compose.yaml`. The published port is `127.0.0.1:55432` only.

```bash
docker compose -f compose.yaml -p panestria-s3 up -d --wait
export PANESTRIA_DATABASE_URL='postgresql://panestria_synthetic:placeholder-not-a-secret@127.0.0.1:55432/panestria_synthetic'
uv run --frozen alembic -c migrations/alembic.ini upgrade head
docker compose -f compose.yaml -p panestria-s3 down -v
```

From an installed wheel, `panestria db upgrade` does the same with the migrations the package ships, and `panestria db status` reports the current revision and head; see [migration safety](../testing/MIGRATION_SAFETY.md#installed-package-panestria-db). `panestria health` exits 0 once the database answers at that head, and a server's `/readyz` is 200 once the dependencies it uses are ready as well; see [readiness](../testing/READINESS.md). `upgrade head` applies every migration in `migrations/versions` through the current head, `0044_activity_page_indexes`; check with `uv run --frozen alembic -c migrations/alembic.ini heads`. Migrations are forward-only ([ADR 0016](../../adr/0016-self-hosted-release-1-scope.md)): every downgrade refuses to discard data, so take a backup before upgrading a database that holds real data and restore it to roll back. A migration blocked by live traffic stops after a 5 s lock timeout and changes nothing; retry while the server is idle. Before upgrading to `0043_side_table_event_seq`, stop every other Panestria process that uses this database. That includes `panestria connections serve`, `python -m panestria.api.serve`, any `panestria mission serve` started with `--research-intake`, and an open `panestria research guide`; let a running `panestria research collect` or `panestria research stage` finish. These write research and connection-review rows and do not check the schema revision when they start. An older process left running saves none of those rows after the upgrade. The connection server answers 503 `database_unavailable` with `"retryable": true`, and `panestria research guide --collection-config` could search and use up one-use fetch reservations before its save fails. Start them again from the upgraded release. See [migration safety](../testing/MIGRATION_SAFETY.md). `down -v` removes only the Compose project volume `panestria_s3_pgdata`. The reset helper refuses any other volume name and refuses a symlink data directory.

After `uv sync --frozen --group dev` has populated the cache, `UV_OFFLINE=1 uv sync --frozen --group dev` reinstalls without network. That check is not a fresh-machine bootstrap.

## Install from a wheel

A wheel built with `WHEEL_REQUIRE_DASHBOARD=1 uv build` after `npm run build` in
`apps/mission-control` carries the migrations, the pinned skills archive and the
Mission Control dashboard. Install it into its own environment, dependencies first
with their pinned hashes, then the wheel without resolving anything else:

```bash
uv venv ~/.local/share/panestria/venv --python 3.12
uv pip install --python ~/.local/share/panestria/venv/bin/python --no-deps --compile-bytecode --require-hashes -r constraints/runtime.txt
uv pip install --python ~/.local/share/panestria/venv/bin/python --no-deps --compile-bytecode panestria-*.whl
```

`--compile-bytecode` compiles the Python files that the command installs. Without it, the first
start of each command and of the server does that and takes about twice as long.

Then, with `PANESTRIA_DATABASE_URL` exported for a dedicated database, run
`panestria db upgrade` and the owner setup in [local Ask setup](../testing/LOCAL_ASK_SETUP.md).
`constraints/runtime.txt` is `uv export` of `uv.lock` (see [its README](../../constraints/README.md)).
`python3 tools/wheel_smoke.py <wheel> --umask 0002 --require-dashboard`, with a
disposable `PANESTRIA_DATABASE_URL`, repeats CI's install check locally.

## Install a release

There is no release yet. When there is one, its page on GitHub has these files: `install.sh`, the
wheel, `runtime.txt` (every Python package with its hash), lists of all components for Python and the
dashboard (`sbom-*.json`), and `SHA256SUMS`. Download `install.sh`, read it, and run it as your normal
user:

```bash
sh install.sh
```

It needs Linux on x86-64, [uv](https://docs.astral.sh/uv/getting-started/installation/) and `curl`. It
downloads the wheel and `runtime.txt` from the same release over HTTPS, and refuses them if their hashes
are not the ones in `install.sh`. uv then installs the packages and refuses every file with another hash.

- `~/.local/share/panestria/versions/<version>/` has the program, one folder for each version.
  `XDG_DATA_HOME` counts.
- `~/.local/bin/panestria` is a link to the version that you use.
- uv keeps a copy of the packages in its cache. If it has no Python 3.12 of its own yet, it downloads one.
  A Python of the system could change with its next update.

If the program does not start any more, run the script again: it installs this version anew. If only a part
of it fails, delete the version's folder first, because the script looks only whether the program starts.
With `sh install.sh --from <folder>` it takes the two files from a folder. uv still fetches the packages.

**Check where the script comes from.** `install.sh` has the hashes of everything that it installs, so
this one check covers all of it. GitHub answers which workflow built the file, and from which tag:

```bash
gh attestation verify install.sh --repo yogeshnaren/panestria \
  --signer-workflow yogeshnaren/panestria/.github/workflows/release.yml \
  --source-ref refs/tags/v<version>
```

`SHA256SUMS` only finds a damaged download. It comes from the same place as the files.

**Upgrade.** Stop the server and everything else that uses the database, and make a backup. Run the
`install.sh` of the newer release, then `panestria db upgrade`, and start the server again. Migrations only
go forward. To go back to an older version, restore the backup that belongs to it, and point the link to its
folder again.

## Make a release

`.github/workflows/release.yml` builds the files, never a person's computer.

1. Set the version in `pyproject.toml`, run `uv lock`, and merge both in a pull request.
2. Wait until CI is green for that merge on `main`.
3. Push the tag `v<version>` for that merge. The workflow refuses a tag that names another version, a
   commit that `main` never pointed to (also one from inside a merged pull request), and one without a green
   CI run of its push.
4. It builds the dashboard and the package, installs the package twice (`tools/wheel_smoke.py` and
   `install.sh`), signs all files with their origin, and creates a **draft** release.
5. Read the draft. Download its files and test them on a clean computer with `--from`, because the script's
   own addresses work only for a published release. Then publish it.

The release is not public before step 5, but two other things are. The signatures are in a public and
permanent log, with the names and hashes of the files, the commit and the workflow. And people with an
account on GitHub can download the files that the workflow keeps for 30 days. If you reject a draft, its
files stay validly signed, so use a new version for the next try.

Started by hand (`workflow_dispatch`), the workflow only builds and tests. It signs and drafts nothing.

The tools that build the wheel are not pinned by hash yet, except hatchling's version.

## Trial record

Fourteen-day trial records date/candidate/task kind/verified result/human acceptance/corrections/approval burden/resources/egress/refusals/incidents. Scope is explicit; no unapproved employer/private data. Candidate-changing fixes revalidate tests and extend/restart relevant observation. Owner accepts/rejects exact candidate/evidence; separate record authorizes SOTA implementation. Maintain accepted MVP and rollback while deciding advanced work.

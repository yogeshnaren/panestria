# Operational implementation and release runbook

Implement diagnostics/recovery with their owning slices. The table below states the required behavior; it is not a list of available commands. Recovery today is through the per-feature CLI commands in the [testing runbooks](../testing/) (for example `build`, `plan`, `background reconcile-run`). `panestria backup` and `panestria restore` are available: see [backup and restore](../user/BACKUP-AND-RESTORE.md) and [what a restore ends](#what-a-restore-ends). `panestria service` runs the server in the background with systemd: see [run as a service](../user/RUN-AS-A-SERVICE.md). `panestria db upgrade` upgrades the database, and the way back is to restore a backup; there is no `rollback` command.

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

Requires Docker Engine 25 or newer and the Compose v2 plugin (2.20.2 or newer), because the database's health check uses `start_interval`. Agents need Docker 28 or newer, for a network that does not reach the computer. This machine used Docker 29.1.3 and Compose v5.6.0. The image digest is pinned in `compose.yaml`. The published port is `127.0.0.1:55432` only.

```bash
docker compose -f compose.yaml -p panestria-s3 up -d --wait
export PANESTRIA_DATABASE_URL='postgresql://panestria_synthetic:placeholder-not-a-secret@127.0.0.1:55432/panestria_synthetic'
uv run --frozen alembic -c migrations/alembic.ini upgrade head
docker compose -f compose.yaml -p panestria-s3 down
```

`down` stops the database and keeps its data. **`down -v` also deletes the volume with all data.** Use it only for a
database that you do not need any more.

From an installed wheel, `panestria db upgrade` does the same with the migrations the package ships, and `panestria db status` reports the current revision and head; see [migration safety](../testing/MIGRATION_SAFETY.md#installed-package-panestria-db). `panestria health` exits 0 once the database answers at that head, and a server's `/readyz` is 200 once the dependencies it uses are ready as well; see [readiness](../testing/READINESS.md). `upgrade head` applies every migration in `migrations/versions` through the current head, `0045_memory_purge`; check with `uv run --frozen alembic -c migrations/alembic.ini heads`. Migrations are forward-only ([ADR 0016](../../adr/0016-self-hosted-release-1-scope.md)): every downgrade refuses to discard data, so take a [backup](../user/BACKUP-AND-RESTORE.md) before upgrading a database that holds real data and restore it to roll back. `panestria db status` advises it when an upgrade is pending and the database holds data; `panestria db upgrade` repeats the advice and goes on, because scripts use it. A migration blocked by live traffic stops after a 5 s lock timeout and changes nothing; retry while the server is idle. Before upgrading to `0043_side_table_event_seq`, stop every other Panestria process that uses this database. That includes `panestria connections serve`, `python -m panestria.api.serve`, any `panestria mission serve` started with `--research-intake`, and an open `panestria research guide`; let a running `panestria research collect` or `panestria research stage` finish. These write research and connection-review rows and do not check the schema revision when they start. An older process left running saves none of those rows after the upgrade. The connection server answers 503 `database_unavailable` with `"retryable": true`, and `panestria research guide --collection-config` could search and use up one-use fetch reservations before its save fails. Start them again from the upgraded release. See [migration safety](../testing/MIGRATION_SAFETY.md). `down -v` removes only the Compose project volume `panestria_s3_pgdata`. The reset helper refuses any other volume name and refuses a symlink data directory.

After `uv sync --frozen --group dev` has populated the cache, `UV_OFFLINE=1 uv sync --frozen --group dev` reinstalls without network. That check is not a fresh-machine bootstrap.

## Install from a wheel

Build the wheel with Git, Node (22.12 or a newer 22) and uv 0.12.3:

```bash
curl -LsSf https://astral.sh/uv/0.12.3/install.sh | sh
```

If you had no uv before, open a new terminal, so that it is found. Then:

```bash
git clone https://github.com/yogeshnaren/panestria
cd panestria/apps/mission-control
npm ci --ignore-scripts --no-audit --no-fund
npm run build
cd ../..
WHEEL_REQUIRE_DASHBOARD=1 uv build --wheel
```

It is in `dist/` then, and carries the migrations, the pinned skills archive and the
Mission Control dashboard. Install it into its own environment, dependencies first
with their pinned hashes, then the wheel without resolving anything else:

```bash
uv venv ~/.local/share/panestria/venv --python 3.12
uv pip install --python ~/.local/share/panestria/venv/bin/python --no-deps --compile-bytecode --require-hashes -r constraints/runtime.txt
uv pip install --python ~/.local/share/panestria/venv/bin/python --no-deps --compile-bytecode dist/panestria-*.whl
```

`--compile-bytecode` compiles the Python files that the command installs. Without it, the first
start of each command and of the server does that and takes about twice as long.

[Exit codes and errors](../testing/CLI_EXIT_CODES.md) lists what every command returns.

Then run `panestria setup`; see [below](#set-up-and-remove-panestria-setup). To do each step yourself instead, export
`PANESTRIA_DATABASE_URL` for a dedicated database and run `panestria db upgrade` and the owner setup in
[local Ask setup](../testing/LOCAL_ASK_SETUP.md).
`constraints/runtime.txt` is `uv export` of `uv.lock` (see [its README](../../constraints/README.md)).
`python3 tools/wheel_smoke.py <wheel> --umask 0002 --require-dashboard`, with a
disposable `PANESTRIA_DATABASE_URL`, repeats CI's install check locally. To start the server at every login,
run [`panestria service install`](../user/RUN-AS-A-SERVICE.md).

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

**Upgrade.** Stop the server with Ctrl+C, or with `systemctl --user stop panestria` if it is a service, and
stop everything else that uses the database. Run the `install.sh` of the newer release, then
`panestria setup`. If the tables have to change, setup shows the command for a backup and stops: make the
backup, run `panestria db upgrade`, and run `panestria setup` again. Then start the server, or run
`panestria service install`. With a service,
[After an upgrade](../user/RUN-AS-A-SERVICE.md#after-an-upgrade) is a shorter way, if the release needs no new
downloads. `panestria doctor` tells you. Migrations only go forward. To go back to an older version, restore the backup
that belongs to it, and point the link to `versions/<version>/bin/panestria` again.

**If you have followed [Getting started](../user/GETTING-STARTED.md) before there was a release**, your
`~/.local/bin/panestria` points to a folder `venv`, and `install.sh` does not touch a link that is not its own.
Remove the link with `rm ~/.local/bin/panestria`, run `install.sh`, and then delete the folder
`~/.local/share/panestria/venv`. Your data is next to it and stays.

**Remove.** Run `panestria uninstall`, and then delete the link and the folder `versions`.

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

## Set up and remove: `panestria setup`

For people who install Panestria for themselves there is [Getting started](../user/GETTING-STARTED.md). This section says
what the commands do.

```bash
panestria setup                    # --yes agrees to the downloads, --port N, --project ID, --json
panestria setup --restore FILE     # begins with the data of a backup; not with --project
panestria model pull               # only the local model; --yes, --json
panestria model graphics-card on   # or off; counts from the next start of the server
panestria uninstall                # --yes; --delete-data also deletes the data
```

`setup` needs no other option, and can be repeated at any time. Every step first looks whether it is done already. So
after an interruption, also by a power loss, the next run goes on. It never installs system packages and never uses
`sudo`. The exit code is 0 when the server can start, and 2 when setup has stopped. With `--json`, the result is then one line on
stderr, the last one, with a `code`, what was `found`, and an `advice`; stdout stays empty. The other two commands stop with
2 as well. None of the three runs as root.

1. It runs the checks of `panestria doctor` that it cannot repair, and shows all problems at once. Too little free memory
   and a battery do not stop it: the server starts, and only refuses questions. Another program that uses the model does
   not stop it either, although the server cannot start until that has ended. Setup says so at the end (`notes` in JSON).
2. It shows what has to be downloaded, and asks. If nothing is missing, it neither asks nor downloads. The images come from
   Docker Hub (about 45 and 160 MB), and the model from `registry.ollama.ai` (986 MB). First it looks whether there is
   room for them, also on Docker's disk, and 2 GiB more.
3. It makes the database, and its tables. Tables that an older version has made are not changed: setup shows the commands
   for a backup and for `panestria db upgrade`, and stops.
4. It prepares the worker image, like `panestria sandbox prepare-image`.
5. It brings the model. If Ollama on this computer has the same files, they are copied; Ollama's own folder is only read.
   Every file gets its name only after its size and its SHA-256 were right. An interrupted download goes on in the middle.
6. It makes the settings, like `panestria local init`.

**Lost settings.** What you save belongs to a project in the database, and `local.json` says which one. If only the token is
missing, setup makes a new one, and each browser then needs a new code. If `local.json` is missing, setup uses the project
that is in the database, and says so. If there are several, it stops and names each with its date and its number of
questions; `panestria setup --project ID` chooses one. Your own changes to `local.json` do not come back.

**Begin with a backup.** `setup --restore FILE` checks the whole file first. It goes on only if this installation has no
settings and its database no data; if setup's own database does not answer, it may have some. Then it does the steps above.
Between 3 and 4, [the restore](#what-a-restore-ends) brings the database and the settings, and updates a backup of an older
version. The port is the one of the backup, unless `--port` names another. `model_cache` stays only if it was outside of the
old installation and the complete model is there; otherwise setup brings the model into its own folder. Until setup is
ready, `.setup.json` has the name and the checksum of the file under `restoring`. As long as the data is not there, a
`setup` without `--restore`, or with another file after the settings have their place, stops with `restore_not_finished`.
With `--json`, the result has `restored`: `created_at` and `notices`.

**The database** is a container `panestria-db-…` with a volume of the same name. The name comes from the installation
folder, so two installations do not disturb each other. PostgreSQL runs in it as a normal user, without capabilities, with
a read-only file system and at most 512 MB of memory. It is reachable only at `127.0.0.1`, on a port that setup chooses
once, between 20000 and 32000. Docker starts it again with the computer. The password is only in `database.url`; if that
file is lost, `setup` sets a new password and keeps the data. If another program takes the port, `setup` makes the
container again with another port, on the same volume.

To use a database of your own, write its address into `database.url` in the installation folder (mode 600). Setup then
makes no container, and never replaces your address. It knows its own database by the port that its container has, however
the address is written, and without the container by the SHA-256 of each address that it has written. If your database has
the project of another installation, the new one uses that project too. For a new project, use an empty database.

**What setup may delete.** It notes in `.setup.json` what it is going to make, before it makes it. Only that, and a container
or volume with its own label, is ever replaced or removed. If something else is in the way, `setup` stops and names it.
`uninstall --delete-data` leaves files that you have put into the installation folder, everything behind a link, and your own
database. It names everything that it is going to delete. The files of the model have one line, with their size.

The command for a backup that it shows, and `setup` before an upgrade, is `panestria backup`. That needs the settings, the
token and the address of this database, but not the server, and it can read the tables of an older version. If one of them is
missing, the command is `pg_dump`; `setup --restore` cannot read its file.

After an interrupted restore, `uninstall --delete-data` also deletes the hidden files and folders that it has left, and an
unfinished database on your own server. It never deletes `build`, `build.json`, `research` and `research.json`, also after an
interrupted restore: you can have gone on with them in another way. It names them.

A restore writes a comment to the database in the same step in which the database gets its name: `panestria: restored from
the backup with the SHA-256 …`. Only by this comment does `setup --restore` know that the backup is back.

`uninstall` also removes the model's container that a killed server of this installation has left. It has to be certain that
this server has ended; otherwise the container stays.

**A folder that was moved or copied.** The name of the container comes from the folder. After a move, Panestria goes on with
the old container, but `uninstall` does not find it under the new name. It then stops, names the container and the old
folder, and removes nothing, also if there is a link at the old place. In a copy, it says that the database belongs to
the first installation, and leaves it.

**Uninstall while something runs.** It stops if the service of this installation is installed, if its server runs, if a
program of yours uses the port and gives no answer, if a program is connected with the database, or if the database runs
but does not say so.

## Find a problem: `panestria doctor`

`panestria doctor` checks everything that Panestria needs, in less than ten seconds, also if Docker or the database hangs. It
changes and downloads nothing. The only programs that it runs are `docker`, with commands that only read, and
`ollama --version`. If the files of an Nvidia graphics card are there, it also runs `nvidia-smi` until you have answered
whether the model may use the card. After a yes, it asks the driver in a small Python program as well.

```bash
panestria doctor
panestria doctor --json
```

Each check has one line: `OK`, `PROBLEM`, or `OPTIONAL` for what only Builds need and for a computer that is too small for
the local model. After a problem comes one sentence that says what to do. The exit code is 0 if Panestria can run, and 1 if
not. With `--json`, `ask_can_run` says whether Ask can run, too. The output never contains a password, a token or the
address of the database, so you can show it to others. It does contain the names of folders, and so your user name.

| Check | What it means |
|---|---|
| `system`, `user`, `python` | Linux on x86-64, a normal user, Python 3.12 or newer |
| `docker` | You can use it without `sudo`, it has version 25 or newer, and it is not rootless, from a snap, in a virtual machine or on another computer. Who can use Docker is as powerful as root |
| `ollama` | The program and its libraries are in `/usr/local`, where the model's container expects them. Its version is shown; Panestria is tested with 0.7.1 |
| `start` | Nothing stops the next start of the model: no other Panestria program of this user that uses it, and no model container that may belong to somebody else. It names the process or the container. What a killed server has left is no problem, because [the next start removes it](../testing/LOCAL_ASK_SERVER.md#after-a-crash) |
| `processor`, `memory`, `power` | [The same rules by which Ask answers](../testing/LOCAL_ASK_SERVER.md): 4 processor threads, 4.5 GiB of memory available, and not on battery unless `allow_battery` is set. With too little memory or on battery the server starts, but refuses each question until that is over. With fewer than 4 threads, or less than 4.5 GiB of memory in all, Panestria [runs without the model](../testing/LOCAL_ASK_SERVER.md#without-a-model), and nothing that only the model needs is a problem |
| `disk` | 2 GiB stay free, and there is room for what setup still has to bring: 1.0 GB for the model and 0.6 GB for the images. Docker's folder counts too if it is on another disk |
| `images` | The pinned images for the model, the workers and the database are here |
| `model` | All files of the pinned model are here and have the right SHA-256. On a slow disk, only the sizes are compared |
| `files` | You can use the settings, the token and the stored address, nobody else can, and they belong together. No advice here costs you what you have saved |
| `database` | It answers, has the tables of this version and knows the owner of the installation |
| `port` | It is free, or the server of this installation runs. Its server holds the lock `local/runtime/primary.lock`, so another installation is not mistaken for it |
| `dashboard` | The package contains it |
| `claude` | Claude Code has the version that Builds need. It is not started |

## What a restore ends

A restored database is a database after a power cut, only older: what it calls unfinished may have finished since.
`panestria restore` therefore settles it (`src/panestria/kernel/restored.py`) before it gets its name. The events
of ended attempts and approvals have the cause `restored_from_backup`.

| In the backup | After the restore |
|---|---|
| Prepared or dispatched effect | Held: the effect is `UNKNOWN` and its task `RECONCILING`. It is never dispatched again; the target is asked |
| Running attempt and its lease (task `LEASED`, `RUNNING` or `VERIFYING`) | `LOST`; the task is `RETRY_WAIT` with a new epoch, so an old worker is refused |
| Attempt of a task in any other state, for example after an integration conflict | Unchanged. Nothing runs, and `plan release-returned` and `plan revise` need it |
| Claim of a plan worker | Unchanged. The restore reports all active claims (`places_held`) and those that no command can release (`places_lost`): a worker was called, and its confirmed return is missing or its attempt was running. See [stop a plan](../testing/PLAN_LIFECYCLE.md) |
| Pending or approved, unused approval | `EXPIRED` or `REVOKED`; it can be requested again. In a project without a policy the kernel cannot revoke an approved one: the restore counts and reports it |
| Policy review, and a memory review without an answer | `DENIED`. An approved memory review or a connection review ends by itself after at most 15 minutes |
| Running Ask | Stopped as interrupted |
| Session and pairing code | Revoked or used |
| Unfinished DBOS workflow | Cancelled in DBOS |
| Background queue | Unchanged. The restore reports how many items wait |

The files get their names before the database does, and the database gets its name in one transaction. After that nothing
removes the files. So a restore that is killed never leaves a database without its files. Before the files are unpacked,
the restore locks every folder into which it writes, and looks again whether the files that were already there are still
the ones of the backup.

The restore also needs the role of the database to create and rename a database. `pg_dump` and `pg_restore` are the ones
of the image in `compose.yaml`; they run in a container of their own on the network of the host, and nothing is pulled.

## Trial record

Fourteen-day trial records date/candidate/task kind/verified result/human acceptance/corrections/approval burden/resources/egress/refusals/incidents. Scope is explicit; no unapproved employer/private data. Candidate-changing fixes revalidate tests and extend/restart relevant observation. Owner accepts/rejects exact candidate/evidence; separate record authorizes SOTA implementation. Maintain accepted MVP and rollback while deciding advanced work.

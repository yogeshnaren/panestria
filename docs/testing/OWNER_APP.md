# The owner app: `panestria serve`

`panestria serve` runs Ask, Mission Control and, optionally, Build in one
foreground process on one loopback port. It replaces running `local serve` and
one `mission-control serve` per mode in separate processes. Those single-mode
commands still work unchanged. This is Release 1 plan item 1.9.

## Start it

After [`panestria setup`](../user/GETTING-STARTED.md), `panestria serve` needs
no options; see [below](#one-installation-no-paths). For a scope of your own,
first complete the [local Ask setup](LOCAL_ASK_SETUP.md). Its `local.json`
names the owner, the project, the one bearer token and the one port. Then,
with the same private `PANESTRIA_DATABASE_URL`:

```sh
panestria serve --config "$HOME/panestria-local-ask/local.json"
```

Add `--build-config /absolute/build.json` to mount Build review, plan acceptance
and runs; the Build configuration must name the same owner and project.
Mission Control is served from the build packaged with panestria; `--assets DIR`
serves another production build instead.

In a terminal the process says when it answers, and at which address. If its output goes to a program or a file, it
prints one line at the start instead, for example
`{"schema_version": 1, "status": "STARTING", "origin": "http://127.0.0.1:8768", "session_scopes": ["activity", "ask", "build"]}`.
It starts the model as `local serve` does. Ctrl+C stops the server and its
model, and so does closing the terminal. [`panestria service install`](../user/RUN-AS-A-SERVICE.md)
starts it at every login instead. A startup failure prints one fixed code, such as
`local_setup_policy_conflict` or `mission_build_required`, and exits 2. If the
server was killed, just start it again; see
[after a crash](LOCAL_ASK_SERVER.md#after-a-crash). What a running server
refuses, and what it writes to stderr when something fails, is in
[errors of the HTTP servers](API_ERRORS.md). How many requests it takes per minute
is in [limits on requests](RATE_LIMITS.md).

`panestria tui --config` works against it with the same `local.json`.
`panestria ask` takes the project, the token file and the origin instead of
`--config`; both use the bearer token:

```sh
panestria ask "Name three prime numbers below 10." \
  --project PROJECT_UUID --token-file "$HOME/panestria-local-ask/local.token" \
  --base-url http://127.0.0.1:8768
```

`PROJECT_UUID` is the `project_id` in `local.json`, and the origin is the
address that the server prints. The answer appears while the model writes it. Add `--json`
for the receipt and usage; then everything comes at the end. Every command follows
the same [exit codes and form of errors](CLI_EXIT_CODES.md).

## One installation, no paths

An installation can keep everything in one folder, `~/.local/share/panestria`. `XDG_DATA_HOME` counts, and
`PANESTRIA_HOME` names another folder, for example for a second installation.

| File | What it is |
|---|---|
| `database.url` | The address of the database, in one line. Only its owner may read it (mode 600) |
| `local/local.json` | The settings of Ask and the dashboard. The token is next to it |
| `models/` | The files of the local model |
| `backups/` | What [`panestria backup`](../user/BACKUP-AND-RESTORE.md) writes |

`panestria setup` makes these files. With them, the commands need no options and no exported address:

```sh
panestria serve
panestria ask "Name three prime numbers below 10."
panestria tui
panestria memory add "I drink tea, not coffee."
panestria pair-code --scope ask
```

[Memories](../user/MEMORY.md) explains the `panestria memory` commands.
In a terminal, `pair-code` prints the code and where to enter it. In a script it prints one JSON object with `code`,
`scope`, `expires_in_seconds` and `origin`.

What you give explicitly comes first:

- `PANESTRIA_DATABASE_URL` in the environment replaces the stored address. An empty value means no database.
- `--config` names other settings. It does not choose the database. If the settings are not those of the
  installation, `panestria serve` needs `PANESTRIA_DATABASE_URL` too, or it answers
  `database_address_required_for_these_settings`. So do `local serve`, `profile serve`, and `local init` with another
  folder than the `local` of the installation.
- `panestria ask` uses the installation only without `--project`, `--base-url` and `--token-file`, so a
  question never goes to a mixture of two servers.

**If you develop Panestria on the same computer:** every command without `PANESTRIA_DATABASE_URL` uses the stored
database, also from a checkout. `panestria db upgrade`, `local init` and `local setup` print the notice
`stored_database_address_used` with the folder before they change it. Migrations only go forward. To keep your
installation out of reach, export the address of a test database, or set `PANESTRIA_HOME` to another folder.

Without an installation these commands answer `setup_required`. An address file that others can read is not
used, and a notice says so. `PANESTRIA_HOME` has to be an absolute path.

## Browser sessions

Browser authority is split into three session scopes, each paired separately:

| Scope | Reaches | Lasts |
|---|---|---|
| `activity` | activity, Build progress, capabilities | 8 hours |
| `ask` | Ask, memory, corrections, local status | 8 hours |
| `build` | Build review and decisions, plans, runs | 1 hour |

A session for any scope may observe activity. An Ask session cannot read a Build
diff, approve a Build or start a run. Print a one-use code for one scope with:

```sh
panestria pair-code --config "$HOME/panestria-local-ask/local.json" --scope ask
```

The code expires after 120 seconds and is paired at `/v1/session/{scope}/pair`.
The command never prints the bearer token. A new code for a scope replaces that
scope's earlier unused code.

## The dashboard

Open the address that the server prints. The page lists one session per
mounted scope (Build only with `--build-config`), each with its own pairing
form and **Log out** button:

1. Run `panestria pair-code --scope ask` and enter the code under **Ask
   session**. The project activity, Ask and
   [Memory](../user/MEMORY.md#in-the-browser) appear.
2. To review, accept or run a Build, pair **Build session** the same way. It
   shows when it expires, one hour later.
3. Pair **Activity session** only for a tab that should observe without Ask or
   Build authority.

Each scope keeps its own CSRF token in the page's memory, and each logout
revokes only that scope's session. If an Ask or Build view is refused, only that
scope is marked unpaired, with the reason: `Build session required` when the
browser holds no Build session (for example, after the hour), or `Build session
ended or was refused` otherwise. The other sessions stay paired.

CSRF tokens are never stored, so after a reload every scope shows **Not paired
in this tab**. A session cookie that is still valid keeps reading activity,
receipts and memories; pair the scope again to submit, change, decide or log out.
The page shows nothing and asks to be reloaded if it names different scopes from the server's
capabilities, or if the server reports Build features that differ from whether
the `build` scope is named.

## Ask after Build setup

Build setup (`panestria build policy-propose` and `policy-confirm`) applies a
broader policy to the project that `local init` set up for offline Ask.
Single-mode `local serve` then refuses to start (`local_setup_policy_conflict`).
The owner app still starts Ask under the new policy, but only if:

- the project has its offline-Ask setup receipt;
- the current policy revision was applied through an approved policy review;
- the new policy still lets `read` act and report.

Ask itself is unchanged under the new policy: it reads and has no cloud route.
`/v1/local/status` reports the policy actually in force, for example
`trust_profile: PERSONAL_SANDBOX`.

## Not in the owner app

The R0 goal, approval and artifact routes (`/v1/goals`, `/v1/approvals`,
`/v1/artifacts`) are not mounted. Nothing outside the dev-only devkit executes
a submitted goal; Build approval goes through the `build` scope and
`panestria build approve`. They return when the worker of plan item 2.3 can
execute goals.

## The home screen of the agents

`panestria serve` does not show it yet. It appears when the server has a launcher for
agents, and that comes with the isolated container
([agent threads](../design/127-AGENT-THREADS.md)). Then `session_scopes` also names
`agents`, and the page has only four things. Pair it with
`panestria pair-code --scope agents`.

- **Needs you** has the requests of all agents, the oldest first. With more than 100,
  it says that there are more. "Allow this once" is for exactly the text that is shown, and
  the page says when you have to scroll to read all of it. A button that has just moved does
  nothing for a second, so that a click cannot hit another request.
- **One field.** Choose an agent, write what it should do and press Enter. That starts a
  thread, and its first line is the name. Shift+Enter begins a new line.
- **Your threads**: those that need an answer first, then the newest. A click opens one, with
  its history and a field for messages. If its program has ended, a message starts it again.
- **More** has the rest: the sessions with their logout, Ask, memory, builds and activity.

An agents session lasts eight hours. It can start and stop agents and answer them, so only
the page that you paired and the token of this server have it. No agent does.

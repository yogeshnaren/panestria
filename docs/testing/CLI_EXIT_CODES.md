# Exit codes and errors of the `panestria` command

| Code | Meaning | What to do |
|---|---|---|
| 0 | The command did its work. | |
| 1 | The command ran, and the answer is no: refused, failed, not ready or not found. Also a fault in Panestria (`unexpected_error`) and a result that could not be written. | Read the reason. |
| 2 | The command could not start its work: wrong options, a missing or wrong configuration, no database, a port that is taken. | Correct it and run the command again. |
| 130 | Stopped with Ctrl+C. | |

Some older commands use 1 where this table says 2, for example `build`, `plan`
and `research` for a missing configuration. Both always mean that the work was
not done, or not confirmed. A server or a terminal view that you stop with
Ctrl+C can also end with 0, because that is how you are meant to stop it.

## Errors

The result is on stdout. An error is one line of JSON on stderr, and stdout
stays empty:

```json
{"code": "database_unavailable"}
```

The reason is in `code`, or in `reason` next to `"status": "UNAVAILABLE"`. It is
a fixed word that a script can compare. The line never quotes a file, a question,
a token or a database address. A line with `notice` may come before it. That is
no error, only something to know, such as `stored_database_address_used`.

There are ten exceptions:

- Wrong options print the usual help text on stderr, for a person, with code 2.
- `doctor`, `health` and `native qualify-build` print their report on stdout also
  when something is not ready, with code 1. So do `build`, `plan` and `background` for
  a Build that failed or was cancelled. If you can do something about the reason,
  such as a full disk, a plain sentence on stderr says so.
- `plan run` and `plan inventory` can print notices about storage on stderr while
  they work. The error is the last line.
- A command that runs a server prints one line on stdout when it starts, and
  writes the log of that server on stderr. `background work` prints what it sees
  on stdout while it works. An error can come after that.
- `memory` prints a sentence for a person instead of JSON, unless you give
  `--json`. Then `message` has the sentence, next to `code`. `memory add` and
  `memory correct` ask for a missing text on stderr if you type it on a terminal.
  `memory purge` asks there whether it should delete. If that takes long, it says
  there how far it is, but not with `--json`.
- `setup`, `model pull`, `model graphics-card` and `uninstall` say on stderr what they do. If they stop,
  they print `Stopped:` with the reason and an advice. With `--json`, which
  `uninstall` does not have, the error is the last line, and `found` and `advice`
  are next to `code`.
- `agents sign-in` prints the page and the code on stdout before it waits for you. An
  error can come after that. In its line, `log` has what a server would write in its log.
- `claude-desktop run` is for the Claude app, not for a person. It answers on stdout in
  the Model Context Protocol, also when something is wrong, and ends when its input ends.
- `ask` on a terminal shows the answer while the model writes it. If an error
  comes then, it marks the text as unconfirmed. In a pipe, and with `--json`,
  stdout stays empty.
- Ctrl+C prints nothing, unless something may have been saved that you should
  check. A closed pipe (`panestria … | head -1`) prints nothing.

If the result cannot be written, the command ends with 1, because its work may be
done: silently for a closed pipe, and with `operating_system_error` for a full
disk. So do not simply run it again.

These reasons can come from any command:

| `code` | Meaning |
|---|---|
| `database_unavailable` | The [database](OWNER_APP.md#one-installation-no-paths) does not answer, or it refuses the connection, for example because the password is wrong. PostgreSQL gives no fixed reason that would tell these apart. |
| `database_schema_not_current` | Run `panestria db upgrade`. |
| `database_disk_full` | The disk of the database is full. |
| `database_statement_timeout`, `database_lock_timeout` | The database was too slow, or another command held what this one needs. Try again. |
| `database_deadlock`, `database_serialization_failure` | Another command changed the same data at the same time. Try again. |
| `terminal_unavailable_check_setup` | The terminal cannot show a full-screen view. Check `TERM`. |
| `operating_system_error` | The system refused something. `error` has its name, such as `ENOSPC` for a full disk, and `at` the place in the code. |
| `unexpected_error` | A fault in Panestria. `error` has its kind and `at` the place in the code. Please report both. |

## Tokens

Every program on a computer can read the options of the others in the process
list. So give a token in a file that only you can read, or in the environment:

```sh
panestria goal status GOAL_UUID --base-url http://127.0.0.1:8000 --token-file ~/private/api.token
PANESTRIA_TOKEN=… panestria approvals --base-url http://127.0.0.1:8000
```

`goal`, `artifact`, `approvals`, `approve` and `deny` still take `--token`, so
that existing scripts work. It is discouraged. `--token-file` wins over the
environment. These commands send the token to `127.0.0.1` or `localhost` only,
through no proxy and to no address that an answer names.

`tests/unit/test_cli_errors.py` runs every command without what it needs. A new
command must have a row there.

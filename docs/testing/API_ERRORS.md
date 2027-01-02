# Errors of the HTTP servers

Every server mode answers a request that it cannot serve with the same JSON:

```json
{"code": "invalid_request", "message": "invalid_request", "correlation_id": "…", "retryable": false}
```

`code` is a fixed word from the program. `message` repeats it. Neither holds a
part of the request, a file name, SQL or the database address. Some newer routes
add the `schema_version` of their contract. `/readyz` has a [format of its
own](READINESS.md).

| Status | Meaning | Codes, among others |
|---|---|---|
| 400, 404, 405, 409, 413, 415, 422, 423, 431 | The request is refused. The same request would be refused again until something else changes. | below |
| 401 | The token or the browser session is missing, wrong or no longer valid. | `unauthorized` |
| 403 | The token or the session is good, but not for this, or the request comes from another page or host. | `session_scope_denied`, `csrf_denied`, `origin_denied`, `invalid_host` |
| 408 | The request did not arrive in time, and its connection is closed. A faster sender can repeat it. | `request_deadline_exceeded` |
| 429 | The sender has used up its [requests for this minute](RATE_LIMITS.md). `Retry-After` says when to come back. | `rate_limited` |
| 500 | A fault in Panestria. The server log says where. | `internal_error` |
| 503 | The server cannot do this now: the database, a file, a model or a worker is not usable, or it does not offer what was asked. | `database_unavailable`, `server_busy`, `build_review_unavailable`, `profile_not_configured`, `model_not_started` |

`retryable` is `true` if the same request can succeed later although nobody
changes anything. That depends on the cause, so one code can come with both
values:

| `true` | `false` |
|---|---|
| The database cannot be used, whatever the reason, or did not answer within 2 seconds | A file or folder is missing or full, or has the wrong owner or mode |
| The server has too many connections | A change is over 64 KiB, is not UTF-8, or its branch is gone (Build review) |
| The sender has used up its requests for this minute | The question was accepted before the failure. It is closed, and the same request only gets its receipt. |
| Another program uses the research folder | This server does not offer what was asked, or a model or a worker is not ready |
| Git needed more than 3 seconds for a change (Build review) | Every other refusal |

A question that fails while its answer is already being streamed has the status
200. The same JSON then comes as the event `error`, and the text before it does
not count.

What is refused, before anything is written:

| Request | Status | Code |
|---|---|---|
| An address that no route has. A slash at the end makes another address. | 404 | `not_found` |
| A method that the address does not have | 405 | `method_not_allowed` |
| No body within 5 seconds for each part, or 10 seconds for all of it | 408 | `request_deadline_exceeded` |
| A body over 64 KiB | 413 | `body_too_large` |
| A `Content-Type` other than `application/json`. A server that also serves browsers needs the header. | 415 | `unsupported_media_type` |
| A body that is not UTF-8, names a key twice, holds a number that JSON does not have, or is nested more than 64 levels deep | 422 | `invalid_body` |
| Any other body that is not JSON or does not fit the contract, or a value in the address or the query that does not fit | 404, 409 or 422 | the code of the route, `invalid_request` or `not_found` |
| A body for a route that needs none, unless it is `{}` | 422 | `invalid_request` |
| Headers over 32 KiB together, or one over 8 KiB: `panestria serve`, the goal API and the connection reviews | 400 | `invalid_request` |
| The same: the Ask page and the dashboard servers of one mode | 431 | `headers_too_large` |

The read-only activity server without a page has no limit of its own for
headers.

If a plan (a POST to `/v1/mission/build/plans` or its `/accept`) is refused and
nothing was written, the answer has the header
`X-Panestria-Mutation: NOT_COMMITTED`. If the header is missing, ask for the plan
before you send it again
([design](../design/90-INTAKE-REJECTION-RECOVERY.md)).

## The server log

An answer with status 500 leaves one line on the server's stderr:

```json
{"event": "internal_error", "correlation_id": "…", "method": "GET", "route": "/v1/activity/goals/{goal_id}/events", "error": "builtins.KeyError", "at": ["panestria/api/routes/activity.py:41 goal_events"]}
```

`correlation_id` is the one of the answer. `error` is the kind of the first
failure, `at` the last places in the code that it came through, the innermost
last. A database error adds its `sqlstate`, an error of the operating system its
`errno`, such as `ENOENT` or `ENOSPC`, and a refusal of Panestria its fixed
`code`. The line never holds the text of the error, because that may quote a
question, a stored value or an address.

| Event | Meaning | How often |
|---|---|---|
| `internal_error` | A fault, answered with 500 | every time |
| `ask_not_closed` | A question failed, and so did closing it. It stays open until its deadline. | every time |
| `database_unavailable` | The database cannot be used. | once a minute for each cause |
| `database_refused_value` | The database refused a value of a request, which got a 422. | the same |
| `ask_resource_unavailable`, `build_intake_unavailable`, `build_progress_unavailable`, `build_review_unavailable`, `research_intake_unavailable`, `run_unavailable` | A file, a folder or a program that the route needs cannot be used. | the same |
| `agent_leftovers_stay` | Docker made something for an agent too late, and the server could not find or remove it at its start. It does nothing, but takes room. `run` says for which run. Without it, the look itself failed, and the line has the kind of error. The next start tries again. | once for each start and run |
| `agent_check_failed` | Whether an agent can be used could not be found out. `agent` says which one. | the same, for each agent |
| `agent_copy_failed` | The project could not be copied for an agent, or the folder of a new thread cannot be. `thread` says for which thread, and a new one has none yet. `cause` is what is wrong, without names of files: which step ended how and, if Git said a known reason, that reason. An error of the operating system has its `errno` instead. | every time |
| `agent_changes_not_read` | What an agent changed in its copy could not be read. `thread` says for which one, and `cause` which step ended how, without names of files. | every time |
| `agent_branch_not_made` | The branch with an agent's changes could not be made in the owner's repository. `thread` and `cause` are as above. | every time |
| `agent_files_not_deleted` | The files of an agent thread could not all be deleted. `thread` says for which one. An error of the operating system has its number. | every time |
| `agent_container_refused` | The container of an agent was not made, or it was not what Panestria had asked for. `run` says for which thread and which start of it, here and below. `cause` says what was wrong. | every time |
| `agent_gate_failed` | The gate to the servers of an agent's vendor could not be opened. `cause` says why: `agent_network_differs` and `agent_container_differs` name what Docker made in another way, `agent_gate_did_not_start` and `agent_gate_did_not_open` mean that its program did not run, and `container_operation_failed` that Docker refused a step, for example because it has no room for one more network. | every time |
| `agent_sign_in_failed` | The owner could not sign in to an agent. `agent` says which one, and `cause` is a fixed word for what was wrong, such as `sign_in_place_is_a_folder`: remove the folder `auth.json` then. | every time |
| `agent_container_ended` | The program of an agent, or its gate, ended with an error or never started. `cause` has the exit code. | at most once for each run |
| `agent_changes_unknown` | Which files of a project have changes without a commit could not be found out. This is no reason against the thread, and the answer says that it is not known. `cause` says which step ended how. An error of the operating system has its `errno` instead. | every time |
| `log_lines_lost` | Nobody took the lines from stderr for a while, for example after Ctrl+S in the terminal. `lines` says how many are missing. The server never waits for them. | after each such time |

A database that is older than the program gives a 500 with the `sqlstate`
`42P01` (a table is missing) or `42703` (a column is missing) in the log. Run
`panestria db upgrade`.

## Tests

`tests/integration/test_malformed_requests.py` takes the routes from the server
modes themselves and sends each of them the cases in
`tests/request_cases_support.py`. A new route is covered at once. If it has a
body, the test asks for one valid document in that file.
`tests/unit/test_request_failures.py` lets the database and the program fail
under every route. `tests/unit/test_failure_log.py` has the log, also with a
stderr that nobody reads.

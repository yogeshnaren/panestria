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
| 400–431, except 429 | The request is refused. The same request would be refused again. | below |
| 500 | A fault in Panestria. The server log says where. | `internal_error` |
| 503, `retryable: true` | The database is stopped, full, or did not answer within 2 seconds, or the server has too many connections. The same request may succeed later. | `database_unavailable`, `activity_unavailable`, `server_busy` |
| 503, `retryable: false` | This server does not offer what was asked, or a model or a worker is not ready. | `profile_not_configured`, `model_not_started` |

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
| Headers over 32 KiB together, or one over 8 KiB | 431 | `headers_too_large` |

One refusal is not about the request itself: `429` with `rate_limited` and
`"retryable": true` says that its sender has used up its [requests for this
minute](RATE_LIMITS.md).

## The server log

An answer with status 500 leaves one line on the server's stderr:

```json
{"event": "internal_error", "correlation_id": "…", "method": "GET", "route": "/v1/activity/goals/{goal_id}/events", "error": "builtins.KeyError", "at": ["panestria/api/routes/activity.py:41 goal_events"]}
```

`correlation_id` is the one of the answer. `error` is the kind of the first
failure, `at` the last places in the code that it came through, the innermost
last. A database error adds its `sqlstate`. The line never holds the text of the
error, because that may quote a question, a stored value or an address.

A database that cannot be used gives a line with the event
`database_unavailable`, at most once a minute for each cause.

## Tests

`tests/integration/test_malformed_requests.py` takes the routes from the server
modes themselves and sends each of them the cases in
`tests/request_cases_support.py`. A new route is covered at once. If it has a
body, the test asks for one valid document in that file.
`tests/unit/test_request_failures.py` lets the database and the program fail
under every route.

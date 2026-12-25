# Limits on requests to the servers with a browser page

A server that a browser can pair with counts requests in windows of one minute.
Each of these has its own budget:

| Who asks | Requests per minute |
|---|---|
| The bearer token of this server | 600 |
| Each paired browser session | 600 |
| Everybody else on one address, with a session cookie that is not (or not yet) known to be good | 60 |
| Everybody else on one address, with a wrong token or without any | 60 |
| Pairing attempts from one address, for all scopes together | 5 |
| Health checks, the page and its files, and unknown addresses, from one address | 120 |

So a program with an old token does not slow down the dashboard, and neither
does a monitor that asks for `/healthz`. The phone server also takes at most 10
pairing attempts per minute from all phones together.

A session belongs to the third row until the server has accepted it once. That
is one request after pairing or after a restart of the server.

## Why 600

This is what one visible dashboard can send while a Build runs and something
changes all the time. A hidden tab sends nothing.

| View | At most | Requests per minute |
|---|---|---|
| Project list and capabilities | 2 requests every 2 seconds | 60 |
| Open goal: snapshot and event stream | 2 requests every second | 120 |
| Pending reviews | 1 every 2 seconds | 30 |
| Run of a plan | 1 every 2 seconds | 30 |
| Build progress and Build review | 1 each every 10 seconds | 12 |
| Together | | 252 |

When nothing changes, the same page sends about 50. Two such windows side by
side need 504. The rest is for a person: a click on another goal sends 2
requests, so 48 clicks still fit into the same minute.

If you add a view that polls, or make one poll faster, update this table.

## When the budget is used up

The answer is `429` with the code `rate_limited`, `"retryable": true`, and the
header `Retry-After` with the seconds until the next window. The dashboard shows
that time, and none of its views reads before it is over. The Ask page also
waits that long before it checks its session again. Both do the same for `503`
with this header, which the server sends while it has too many connections
([errors](API_ERRORS.md)).

Tests: `tests/unit/test_browser_security.py`, `tests/integration/test_session_checks.py`
and, for the pages, `apps/mission-control/tests/poll.mjs` and
`tests/fixtures/ask_session_checks.cjs`.

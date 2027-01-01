# Limits on requests to the servers with a browser page

A server that a browser can pair with counts requests in windows of one minute.
Each of these has its own budget:

| Who asks | Requests per minute |
|---|---|
| The bearer token of this server | 720 |
| Each paired browser session | 720 |
| Everybody else on one address, with a session cookie that is not (or not yet) known to be good | 60 |
| Everybody else on one address, with a wrong token or without any | 60 |
| Pairing attempts for all scopes together: each paired session, and everybody else on one address | 5 |
| Health checks, the page and its files, and unknown addresses: each paired session, and everybody else on one address | 120 |

The [Claude extension](../design/128-CLAUDE-DESKTOP.md) has a key of its own that only two addresses know. So it counts
as everybody else without a token.

So a program with an old token does not slow down the dashboard, and neither
does a monitor that asks for `/healthz`. The phone server also takes at most 10
pairing attempts per minute from all phones together.

A session has its own budgets from the moment it is paired until the server
refuses it. The server remembers the 128 sessions that it used last, and only
in memory. So after a restart, a session belongs to the third row until its
first request is accepted. If other programs have used up that row, the page
waits for the next minute, and again if they do the same in that one. The first pairing of a browser counts together with
everybody else on its address, too.

## Why 720

This is what one visible dashboard can send while a Build runs and something
changes all the time. A hidden tab sends nothing.

| View | At most | Requests per minute |
|---|---|---|
| Project list and capabilities | 2 requests every 2 seconds | 60 |
| Open goal, once its history is there: snapshot and event stream | 2 requests every second | 120 |
| Pending reviews | 1 every 2 seconds | 30 |
| Run of a plan | 1 every 2 seconds | 30 |
| Build progress and Build review | 1 each every 10 seconds | 12 |
| Together | | 252 |

When nothing changes, the same page sends about 50. Two such windows side by
side need 504, which leaves 216 for a person. A click on another goal reads its
history in pages of 50 events. It sends 2 requests, and one more for every 50
events: 4 for a Build with 100 events, so 54 such clicks fit into the same
minute. A goal with 2,000 events needs 42.

The page for agent threads comes later. All threads and the open one, each read
every 2 seconds, will add 60: then two windows need 624, which leaves 96.

If you add a view that polls, or make one poll faster, update this table.

## When the budget is used up

The answer is `429` with the code `rate_limited`, `"retryable": true`, and the
header `Retry-After` with the seconds until the next window. The dashboard shows
that time under "Connection", and none of its views reads before it is over.
Then each view reads at its usual time. Only a refused pairing attempt stops
nothing else, because it has a budget of its own. The Ask page also waits that
long before it checks its session again. Both do the same for `503` with this
header, which the server sends while it has too many connections
([errors](API_ERRORS.md)).

A question that is refused like this was never submitted. Both pages say so and
keep its text, and nothing sends it again by itself. The terminal app says that
the question was not sent, and `panestria ask` prints the code and ends.

Tests: `tests/unit/test_browser_security.py`, `tests/integration/test_session_checks.py`
and, for the pages, `poll.mjs`, `busy.mjs` and `journey.mjs` in
`apps/mission-control/tests` and `tests/fixtures/ask_session_checks.cjs`.

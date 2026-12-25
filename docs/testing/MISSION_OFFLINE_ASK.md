# Offline Ask in Mission Control

This explicit mode connects Mission Control to the existing local Ask runtime.
It runs one configured local model, shows its answer and measured receipt, and
supports cancellation and receipt recovery. It enables no Claude/cloud route,
profile context, Delegate or Build submission. The ordinary metadata observer
still cannot run a question. The owner's existing observer on8770 is unchanged.

## Run with an existing offline Ask setup

First complete [local Ask setup](LOCAL_ASK_SETUP.md): private settings, migrated
dedicated project/database and the already prepared pinned model cache. This
mode does not download a model, initialize a database or reuse a running model
container. Do not run a second model service alongside your existing local Ask
server; stop your own foreground instance with Ctrl+C before selecting this UI.
An occupied port or existing model service refuses startup without killing it.

Build the production frontend with the supported Node/npm versions from the
[observer guide](MISSION_CONTROL_OBSERVER.md), using the same source checkout:

```bash
npm ci --prefix apps/mission-control --ignore-scripts --no-audit --no-fund
npm run build --prefix apps/mission-control

uv run --frozen panestria local serve \
  --config /ABSOLUTE/EXISTING/PRIVATE/LOCAL_CONFIG.json \
  --mission-assets "$PWD/apps/mission-control/dist"
```

Load your existing private database environment in this terminal as described in
local setup. The service remains in the foreground; leave it running while using
the page. Ctrl+C stops its owned runtime. `--mission-assets` selects this mode;
omitting it preserves the original plain local Ask page. This mode currently
requires127.0.0.1 and refuses combined profile/review modes. No LAN/phone access
is enabled. Compiled assets must be local, complete and bounded.

In a second terminal with that same environment/check-out:

```bash
uv run --frozen panestria local pair-code \
  --config /ABSOLUTE/EXISTING/PRIVATE/LOCAL_CONFIG.json
```

Open the loopback URL/port from your local configuration, enter the one-use code
within120seconds and choose **Pair**. This mode has its own cookie and session
purpose: observer/plain-Ask/review sessions do not authorize it. Keep tokens and
credentials out of the page/URLs. Do not replace the existing8770 observer's
settings or launcher with local Ask settings.

## Test and expected results

1. **Ask** appears after pairing. Write a short, nonsecret question in the field
   **Question**. **Ctrl+Enter** (on a Mac: **Cmd+Enter**) or the button **Ask**
   sends it; **Enter** starts a new line. A question has at most 4096 bytes of
   UTF-8, an answer at most 512 tokens, and the work ends after 60 seconds.
   Loading the model for the first time can take time. Each question is sent
   once: there is no automatic retry and no provider fallback. The text appears
   while the model writes it, under **Answer, still being written**. It is not
   confirmed yet.
2. The finished answer is shown literally below the question, with the memories
   that it used, or **No memory was used.** If it reached its maximum length,
   the page says that it was cut. Treat model output as untrusted. After a
   refusal the page says what happened and what you can do, in the words of the
   server, and your question stays in its field. An answer stays on the page until
   the next one begins.
3. **Stop** asks the server to stop the question. **Stopped. This question has no
   answer.** appears only when the server has confirmed it, and the text so far
   is removed. If the server does not confirm it, the page closes the connection
   and asks what became of the question.
4. If the connection is lost, the page asks the server what became of the
   question. This only reads. While the server does not answer, or has a fault, the
   page says that it is not known, blocks another question and offers **Check
   again**. If the server has no record of the question, it was not answered. Text that
   was already shown stays under **Incomplete answer: the rest did not come**.
   An answer that did not reach the page cannot be fetched later, because it was
   never retained. Then ask the question again.
5. After an answer the field is empty, and you can ask the next question at once.
   A page reload discards the question, the answer and the memory-only CSRF
   value. **Technical details** has the request ID, the state, the model, the
   context pack, the trace, and the measured times and tokens. There you can also
   look up a request by its ID. Pair again to ask, stop or log out.
6. **Memory** lists, saves, corrects, forgets, restores, pins and deletes what
   answers may use; see [the guide](../user/MEMORY.md#in-the-browser). **Open**
   beside a memory below an answer shows it, and says if it was changed since. A
   change whose response is lost is shown as unconfirmed, and is never sent
   twice. A long deletion needs several requests; the page sends them one after
   the other, until it is done, the page is left or the session ends.
7. **Log out** revokes the session and clears the private view. Questions and
   answers are never placed in browser storage, URLs or the activity ledger.
   The words of a memory search are in the address of that one request to this
   computer, but not in the address of the page.
   No durable conversation history or encrypted profile context is enabled.

For an actual local model readiness/quality check, use the existing local setup
and inference qualification instructions. The focused tests below use explicit
nonlive model/process/hardware fixtures; they cannot qualify actual inference:

```bash
uv run --frozen pytest tests/integration/test_mission_offline_ask.py \
  tests/integration/test_mission_ask_page.py tests/integration/test_mission_memory.py -q
```

They use production assets, cached Chromium, physical loopback HTTP, a real CLI
pairing-code command and isolated PostgreSQL55439. They exercise inert hostile
answer text, no retention, canonical cancellation, ambiguous response recovery,
no redispatch/fallback and model refusal. Do not run55439 suites concurrently.
Source-bound original reports are indexed in
`evidence/mission-offline-ask-2026-10-22/report.json`.

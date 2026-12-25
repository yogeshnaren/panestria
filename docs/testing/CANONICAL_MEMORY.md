# Canonical memory interfaces

The configured Ask API exposes `/v2/memory` alongside the compatible `/v1`
surface. Use the existing scoped CLI token or paired browser session; owner,
project, Host/Origin, CSRF and transaction reauthorization still apply. No
provider call is needed for memory operations. The old running demo does not
automatically gain routes from a newer source checkout.

Pairing now installs one HttpOnly, SameSite=Strict application-path cookie so
the same scoped session reaches both API versions. Re-pair a browser that still
has the older `/v1`-only cookie to use `/v2`. Pairing removes that legacy path;
logout revokes the database session and clears both current and legacy paths.
Exact Host/Origin, CSRF, expiry and owner/project checks still apply at each API
route. Test with `uv run --frozen pytest tests/integration/test_browser_v2_session.py`;
it uses a real cookie jar and synthetic PostgreSQL, without inference.

POST `/v2/memory` accepts the normal bounded memory fields plus an explicit
integer `schema_version: 2`. `label` must be PUBLIC, INTERNAL, CONFIDENTIAL or
RESTRICTED. PRIVATE and UNKNOWN are rejected. The response gives the new item,
source, revision and row-version references, with schema version 2.

[`panestria memory`](../user/MEMORY.md) offers these routes to an owner as
commands. It needs the running app and its token, and no database address.

GET `/v2/memory` lists the caller's memories, the newest text first, suppressed
and ended ones too. `limit` is 1 to 20. `item_id` may be the beginning of an item
id, or of the source id that an answer names. `next_cursor` goes into `before` for
the next page; it is a revision id, and a revision never moves, so a correction
between two pages repeats nothing. Each entry has all fields that a correction
must send again, because a correction replaces the whole document. A suppressed
memory is in this list with its text and its digest. That is intended: the owner
has to recognise it to restore it or to purge it.

GET `/v2/memory/search?q=...` and `/v2/memory/{item_id}` return canonical primary
labels and source classification lineage. An old PRIVATE source appears as
RESTRICTED, with PRIVATE retained as `classification.original_label` in the
audit metadata. `/v1` source/history representations keep the original labels.
Neither view grants cloud permission or changes an old source/attempt identity.

The history of a suppressed memory comes without its texts, in both versions:
`body` and the digests are null, and `text_omitted` is true. `include_text=true`
asks for them. A digest goes with its text, because a short text can be guessed
from it. `panestria memory show` asks for them: its user named that memory.

A purged memory has no texts at all. Its history has the state `PURGED`, no
revisions, and who purged it and when. In the list it appears only under
`purged`, for an `item_id` that names it.

Correction and review routes:

- POST `/v2/memory/{item_id}/correct`: `expected_version`, version-2 `document`,
  and optional `review_id`.
- POST `/v2/memory/{item_id}/privacy-review`: the same expected version/document,
  without a supplied review ID. The preview shows the effective old class and
  preserves the original legacy value separately.
- POST `/v2/memory-reviews/{review_id}/decision`: the exact `effect_digest` and
  `approve` or `deny`. A decision alone does not apply a correction.
- POST `/v2/memory/{item_id}/suppress` and `/unsuppress`: the exact
  `expected_version`.

- GET `/v2/memory/{item_id}/purge`: what a purge would delete now, in numbers,
  and the ids of copies that would stay. It changes nothing. The state is
  `PURGING` if a purge has begun and is not done.
- POST `/v2/memory/{item_id}/purge`: the exact `expected_version`, and optionally
  `rewrite`. Irreversible. The answer has the numbers of what was deleted, and
  the state: `PURGED`, or `PURGING` if the same request has to be sent again.
  `old_copies_removed` and `old_copies_reason` are about the files.

A change that waited for another one of the same item is refused with
`version_conflict`, and nothing is written.

## Purge

[The guide](../user/MEMORY.md#delete-for-good) says what an owner gets. This is
how it works.

- One function in the database, `panestria.purge_memory` (migration 0045), does
  all of it. It is SECURITY DEFINER with a fixed search path, takes the owner and
  the project with the item, and only its owner may call it, unless it is granted. The
  triggers that keep rows immutable stay in force. They let a change through only
  for the purge that works in the same transaction, only for a row of its memory,
  and only if the new row is exactly what a purge has to leave.
- `memory_tombstone` has the item id, the ids of the sources, the counts, the
  owner and the time. It has no text, no key and no digest of a text. It is
  written when the purge begins. `purged_at` is empty until the texts are gone,
  and only then the API calls the memory `PURGED`. A memory with a tombstone
  never becomes active again (`memory_purge_begun`). For a note
  from a Build it keeps the address of the Build, so that the same note is not
  imported again.
- Digests go too: of the texts, of the prompts that had them, of the answers to
  those prompts, and of records that contain one of these digests. A short text
  can be guessed, and its digest confirms the guess. A receipt then has zeros or
  null in their place, and `response_digest_mode` is `OMITTED_PURGED_MEMORY`.
  The same holds for a question or an answer whose digest equals the one of a
  text, although the memory was not part of it. Digests of other questions stay.
- The route works in many transactions. The first suppresses the memory and
  writes the tombstone. From then on no question uses it, so no question waits
  for the others. Each of them clears 500 answers, and the last one deletes the
  texts. After 50 seconds the route answers with the state `PURGING` and the
  numbers so far. The same request then goes on; the command line does so by
  itself. Until it is done, `GET /v2/memory` has the id in `purging`, on every
  page: first those of the page, then up to 20 others. The state of the memory
  there is `SUPPRESSED`, and its text is still in the list. The connection of the
  route waits 75 seconds for one reply, not ten as others do, because one step
  may take 60. An answer that is being written with the memory ends normally,
  without a digest.
- Once the purge has begun, any `expected_version` is accepted: whoever got no
  answer sends the same request again. A purge that is done deletes nothing more
  and gives the same answer.
- Words are compared after NFKC and lower case, without punctuation, and only
  as whole words. In scripts without spaces each sign counts as a word. A copy
  only inside of longer words stays, and the preview names it (`similar`, at most
  20, and `similar_count`). `other_memories` have the whole words and stay too.
  `single_word` is true if a text of the memory is one word.
- The last step is `VACUUM FULL` of the tables with texts, on a connection of its
  own. A repeated request tries it again. `old_copies_reason` says why
  `old_copies_removed` is false: `in_use` (another transaction still reads the
  rows or uses the table), `too_slow` (a table needs more than 1.5 seconds, in
  which questions wait for it) or `failed` (for example a full disk). With
  `"rewrite": true` the tables get up to a minute together, and questions can
  fail meanwhile. Tables with digests get a plain `VACUUM`. It makes the place of
  the old rows free, but does not overwrite it. So bytes of a digest can stay in
  such a file until a new row takes their place, also if `old_copies_removed` is
  true. That value speaks of the texts.
- PostgreSQL also keeps samples of column values for its planner. Migration 0045
  turns that off for columns with texts or digests.

Lowering an effective class requires that exact one-use owner review. A v2
review cannot be consumed by a similar v1 document. Old PRIVATE is effectively
RESTRICTED when comparing downgrades. New contexts derive canonical classes;
missing/unknown provenance denies. Existing private pending packs keep their
original bytes/hash and are checked using restrictive effective semantics.

All four classes can be processed locally under the existing policy axes.
Current cloud policy and SDK defaults permit only PUBLIC. INTERNAL and
CONFIDENTIAL need future separately versioned class-specific grants; the legacy
allow_private_cloud flag cannot grant them. Restricted, unresolved legacy and
unknown inputs do not go to cloud providers or automatic fallback.

Migration 0019 changes active label constraints without rewriting rows. Once
INTERNAL/CONFIDENTIAL records exist, downgrade refuses to discard or relabel
them. Use forward repair or an explicitly reviewed compatible backup.

Run affected checks from this candidate checkout with Docker available:

```bash
uv run --frozen pytest tests/integration/test_canonical_memory_v2.py \
  tests/integration/test_classification_ledger.py \
  tests/integration/test_memory_api.py tests/integration/test_memory_restore.py \
  tests/integration/test_memory_list.py tests/integration/test_memory_cli.py \
  tests/integration/test_memory_guide.py
```

These use disposable databases and synthetic data. Required live provider,
host, phone and owner-trial checks remain separate. Classification progress is
not encrypted-profile enablement or full MVP acceptance.
